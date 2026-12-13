#!/usr/bin/env python3
"""
Script to back up UniFi Network Application (controller) config locally, and also
decrypt and write markdown and JSON summaries of some of the more useful bits.

MIT license. Copyright 2021-2024 Jason Antman.

Canonical source:

https://github.com/jantman/misc-scripts/blob/master/unifi_backup.py
"""

import sys
import os
import requests
from urllib.parse import urljoin
from dateutil.parser import parse
from datetime import datetime, timedelta, date, timezone
from tzlocal import get_localzone
import urllib3
import argparse
try:
    from Crypto.Cipher import AES
except ImportError:
    from Cryptodome.Cipher import AES
from binascii import unhexlify
from zipfile import ZipFile
from tempfile import mkstemp
import subprocess
import gzip
import bson
import json
from json import JSONEncoder
from time import mktime
from tabulate import tabulate
from typing import Any, Dict, List, Optional, Tuple
from socket import inet_aton
import logging
from ipaddress import IPv4Address, ip_address, ip_network

FORMAT = "[%(asctime)s %(levelname)s] %(message)s"
logging.basicConfig(level=logging.WARNING, format=FORMAT)
logger = logging.getLogger()

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class MagicJSONEncoder(JSONEncoder):
    """
    Customized JSONEncoder class that uses ``as_dict`` properties on objects
    to encode them.
    """

    def default(self, o):
        if hasattr(o, 'as_dict') and isinstance(type(o).as_dict, property):
            d = o.as_dict
            d['class'] = o.__class__.__name__
            return d
        if isinstance(o, datetime):
            return mktime(o.timetuple())
        if isinstance(o, date):
            return {
                'class': 'date',
                'str': o.strftime('%Y-%m-%d'),
                'ts': mktime(o.timetuple()),
                'year': o.year,
                'month': o.month,
                'date': o.day
            }
        if isinstance(o, bson.objectid.ObjectId):
            return str(o)
        if isinstance(o, type(b'')):
            return None
        if isinstance(o, IPv4Address):
            return str(o)
        return super(MagicJSONEncoder, self).default(o)


def _ip_sort_key(value):
    """Sort key that orders IP addresses numerically.

    Falls back to a string-based key for values that aren't valid IPv4
    addresses, so a malformed/empty entry can't break sorting.
    """
    try:
        return (0, int(IPv4Address(value)))
    except (ValueError, TypeError):
        return (1, str(value))


class UniFiBackup:

    # from: https://github.com/zhangyoufu/unifi-backup-decrypt
    KEY = unhexlify('626379616e676b6d6c756f686d617273')
    IV = unhexlify('75626e74656e74657270726973656170')

    FIRMWARE_API_URL = 'https://fw-update.ubnt.com/api/firmware-latest'

    IGNORE_COLLECTIONS = [
        'admin_access_log', 'alarm', 'alert', 'alert_setting',
        'diagnostics_config', 'event', 'rogue', 'user', 'user_session_log'
    ]

    MARKDOWN_SUMMARY_TABLES = [
        {
            'title': 'Admins',
            'collection': 'admin',
            'sort': 'name',
            'fields': ['name', 'email', '_id']
        },
        {
            'title': 'Device List',
            'collection': '__devices',
            'sort': 'sortkey',
            'fields': ['name', 'ip', 'type', 'model', 'mac', 'version', 'available']
        },
        {
            'title': 'Switch Ports',
            'collection': '__ports',
            'sort': 'sortkey',
            'fields': [
                'Device / Port', 'Name', 'VLAN(s)', 'Speed', 'PoE Enabled',
                'PoE Active'
            ]
        },
        {
            'title': 'Fixed IP Leases',
            'collection': '__fixedip',
            'sort': 'ipaddr',
            'sort_ip': True,
            'fields': ['IP', 'Name', 'MAC', 'Network', 'WLAN', 'Enforced']
        },
        {
            'title': 'Static DNS',
            'collection': 'static_dns',
            'sort': 'key',
            'fields': ['key', 'enabled', 'record_type', 'value', 'ttl', 'weight', 'port', 'priority']
        },
        {
            'title': 'Client DNS Records',
            'collection': '__client_dns',
            'sort': 'sortkey',
            'fields': ['Record', 'Client', 'MAC', 'IP', 'Enabled']
        },
        {
            'title': 'Client Network Overrides',
            'collection': '__network_overrides',
            'sort': 'sortkey',
            'fields': ['Client', 'MAC', 'Network']
        },
        {
            'title': 'Traffic Rules',
            'collection': '__traffic_rules',
            'sort': 'description',
            'fields': ['description', 'enabled', 'action', 'sources', 'direction', 'targets']
        },
        {
            'title': 'Firewall Zones',
            'collection': '__firewall_zones',
            'sort': 'sortkey',
            'fields': ['Zone', 'Type', 'Networks']
        },
        {
            'title': 'Firewall Policies',
            'collection': '__firewall_policies',
            'sort': 'sortkey',
            'fields': [
                'Source Zone', 'Destination Zone', 'Index', 'Name', 'Enabled',
                'Action', 'Source', 'Destination', 'Protocol', 'IP Version',
                'States', 'Logging', 'Schedule'
            ]
        },
        {
            # only present when the controller was queried (not with -f);
            # the columns are the zone names
            'title': 'Firewall Zone Defaults',
            'collection': '__firewall_zone_defaults',
            'sort': 'sortkey',
            'fields': None
        },
        {
            'title': 'Security',
            'collection': '__security',
            'sort': 'sortkey',
            'fields': ['Setting', 'Value']
        },
        {
            'title': 'Port Forwards',
            'collection': 'portforward',
            'sort': 'name',
            'fields': ['name', 'enabled', 'pfwd_interface', 'destination_ip', 'dst_port', 'fwd', 'fwd_port', 'proto', 'log', 'src']
        }
    ]

    def __init__(self, outdir, outfile, dump_all_collections=False):
        self.outdir: str = outdir
        self.destpath: str = outfile
        self.dump_all_collections: bool = dump_all_collections
        self._firmware_fetch_failed: bool = False
        # all firewall policies from the controller's v2 API, including the
        # predefined ones that aren't in the backup; None if not fetched
        self._v2_firewall_policies: Optional[List[dict]] = None
        logger.debug('Output directory: %s', self.outdir)
        if not os.path.exists(outdir):
            logger.debug('Creating output directory')
            os.mkdir(outdir)

    def _sorted_dict_repr(
        self, d: dict, ignore_keys: Optional[List[str]] = None,
        ignore_values: Optional[List[str]] = None
    ) -> str:
        if not ignore_keys:
            ignore_keys = []
        if not ignore_values:
            ignore_values = ["", None, []]
        s: str = ''
        for x, y in sorted(
            {
                k: v for k, v in d.items()
                if k not in ignore_keys and v not in ignore_values
            }.items(), key=lambda a: str(a[0]).lower()
        ):
            if x == 'mac':
                s += f'{x}=``{y}`` '
            else:
                s += f'{x}={y} '
        return s

    # substrings of key names that must never be printed by the sections that
    # use _is_secret_key()
    SECRET_KEY_PARTS: Tuple[str, ...] = (
        'passphrase', 'password', 'psk', 'secret', 'private_key',
        'preshared_key', 'token'
    )

    @classmethod
    def _is_secret_key(cls, key: str) -> bool:
        k: str = str(key).lower()
        return k.startswith('x_') or any(p in k for p in cls.SECRET_KEY_PARTS)

    @staticmethod
    def _resolve_value(value: Any, names: Dict[str, str]) -> Any:
        """
        Replace an ID (or MAC), or each one in a list, with its name from
        ``names``. Anything not found is returned unchanged; lists are sorted.
        """
        if isinstance(value, list):
            return sorted(
                [str(names.get(str(x).lower(), x)) for x in value]
            )
        if value in ('', None):
            return value
        return names.get(str(value).lower(), value)

    def _resolve_ids(self, d: dict, lookups: Dict[str, Dict[str, str]]) -> dict:
        """
        Return a copy of ``d`` where the values of the keys in ``lookups``
        (key name -> {id: name}) are replaced by names.
        """
        result: dict = dict(d)
        for key, names in lookups.items():
            if key in result:
                result[key] = self._resolve_value(result[key], names)
        return result

    def _do_firewall_zones(
        self, zones: dict, networkconf: dict
    ) -> Dict[str, dict]:
        """Rows for the Firewall Zones table, keyed by zone ID."""
        result: Dict[str, dict] = {}
        for zone_id, z in zones.items():
            name: str = str(z.get('name', zone_id))
            nets: List[str] = sorted(
                str(n.get('name')) for n in networkconf.values()
                if str(n.get('firewall_zone_id')) == str(zone_id)
            )
            result[str(zone_id)] = {
                'sortkey': [name.lower(), str(zone_id)],
                'Zone': name,
                'Type': f'built-in ({z["zone_key"]})' if z.get('zone_key') else 'custom',
                'Networks': ', '.join(nets),
            }
        return result

    def _policy_endpoint(self, e: dict, names: Dict[str, str]) -> str:
        """
        Describe the source or destination of a zone-based firewall policy,
        without its zone. ``names`` maps network IDs, firewall group IDs and
        client MACs to names. Fields this doesn't know about are appended as
        ``key=value`` instead of raising, so that a new kind of policy can't
        stop the backup.
        """
        used: List[str] = [
            'zone_id', 'matching_target', 'matching_target_type', '_class',
            'port_matching_type', 'match_opposite_ips', 'match_opposite_ports'
        ]
        target: str = str(e.get('matching_target', 'ANY'))
        desc: str
        if target == 'ANY':
            desc = 'Any'
        elif target == 'IP':
            used += ['ips', 'ip_group_id']
            if e.get('ip_group_id'):
                desc = f'IP list {self._resolve_value(e["ip_group_id"], names)}'
            else:
                desc = 'IPs ' + ', '.join(str(x) for x in e.get('ips') or [])
        elif target == 'NETWORK':
            used.append('network_ids')
            desc = 'Networks ' + ', '.join(
                self._resolve_value(e.get('network_ids') or [], names)
            )
        elif target == 'CLIENT':
            used.append('client_macs')
            desc = 'Clients ' + ', '.join(
                self._resolve_value(e.get('client_macs') or [], names)
            )
        else:
            desc = target
        if e.get('match_opposite_ips'):
            desc = 'NOT ' + desc
        port_type: str = str(e.get('port_matching_type', 'ANY'))
        if port_type != 'ANY':
            used += ['port', 'port_group_id']
            desc += ' NOT' if e.get('match_opposite_ports') else ''
            if port_type == 'SPECIFIC':
                desc += f' port {e.get("port")}'
            elif port_type == 'OBJECT':
                desc += f' port list {self._resolve_value(e.get("port_group_id"), names)}'
            else:
                desc += f' port {port_type}'
        extra: dict = {
            k: self._resolve_value(v, names) for k, v in e.items()
            if k not in used and not self._is_secret_key(k)
        }
        rest: str = self._sorted_dict_repr(
            extra, ignore_values=['', None, [], False]
        ).strip()
        return f'{desc} ({rest})' if rest else desc

    def _do_firewall_policies(
        self, policies: dict, zones: Dict[str, str], names: Dict[str, str]
    ) -> Dict[str, dict]:
        """Rows for the Firewall Policies table, keyed by policy ID."""
        result: Dict[str, dict] = {}
        for policy_id, r in policies.items():
            src: dict = r.get('source') or {}
            dst: dict = r.get('destination') or {}
            src_zone: str = str(zones.get(str(src.get('zone_id')), src.get('zone_id')))
            dst_zone: str = str(zones.get(str(dst.get('zone_id')), dst.get('zone_id')))
            index: int = r.get('index') if isinstance(r.get('index'), int) else 0
            name: str = str(r.get('name', ''))
            proto: str = str(r.get('protocol', ''))
            if r.get('match_opposite_protocol'):
                proto = 'NOT ' + proto
            for k in ['icmp_typename', 'icmp_v6_typename']:
                if 'icmp' in proto and r.get(k) not in (None, '', 'ANY'):
                    proto += f' {r[k]}'
            states: str = str(r.get('connection_state_type', ''))
            if r.get('connection_states'):
                states += ' ' + ','.join(sorted(str(x) for x in r['connection_states']))
            schedule: dict = r.get('schedule') or {}
            result[str(policy_id)] = {
                'sortkey': [src_zone, dst_zone, index, name, str(policy_id)],
                'Source Zone': src_zone,
                'Destination Zone': dst_zone,
                'Index': r.get('index'),
                'Name': name,
                'Enabled': r.get('enabled'),
                'Action': r.get('action'),
                'Source': self._policy_endpoint(src, names),
                'Destination': self._policy_endpoint(dst, names),
                'Protocol': proto,
                'IP Version': r.get('ip_version'),
                'States': states,
                'Logging': r.get('logging'),
                'Schedule': '' if schedule.get('mode', 'ALWAYS') == 'ALWAYS'
                else self._sorted_dict_repr(schedule).strip(),
            }
        return result

    def _do_zone_defaults(
        self, predefined: Dict[str, dict], zones: Dict[str, str]
    ) -> Dict[str, dict]:
        """
        Rows for the Firewall Zone Defaults table, keyed by source zone name:
        for each pair of zones, the action of the last (highest index)
        predefined policy, which is the pair's catch-all default. A Block is
        shown as "Block, allow return" when a built-in policy (one not
        generated from a custom policy) allows return traffic for the pair.
        """
        last: Dict[Tuple[str, str], dict] = {}
        allow_return: List[Tuple[str, str]] = []
        for r in predefined.values():
            pair: Tuple[str, str] = tuple(  # type: ignore[assignment]
                str(zones.get(str(x), x)) for x in [
                    (r.get('source') or {}).get('zone_id'),
                    (r.get('destination') or {}).get('zone_id')
                ]
            )
            if pair not in last or (
                (r.get('index') or 0), str(r.get('_id'))
            ) > ((last[pair].get('index') or 0), str(last[pair].get('_id'))):
                last[pair] = r
            if (
                r.get('action') == 'ALLOW' and not r.get('origin_type') and
                r.get('connection_state_type') == 'RESPOND_ONLY' and
                r.get('enabled', True)
            ):
                allow_return.append(pair)
        names: List[str] = sorted(
            set(zones.values()) | {x for pair in last for x in pair},
            key=lambda x: (x.lower(), x)
        )
        result: Dict[str, dict] = {}
        for src in names:
            row: dict = {'sortkey': [src.lower(), src], 'From / To': src}
            for dst in names:
                row[dst] = str(
                    last.get((src, dst), {}).get('action', '')
                ).capitalize()
                if row[dst] == 'Block' and (src, dst) in allow_return:
                    row[dst] += ', allow return'
            result[src] = row
        return result

    def _do_security(
        self, settings: dict, netnames: Dict[str, str]
    ) -> Dict[str, dict]:
        """
        Rows for the Security table, keyed by row label: the main IDS/IPS and
        related security settings, from the ``setting`` collection.
        """
        by_key: Dict[str, dict] = {
            str(x.get('key')): x for x in settings.values()
        }
        ips: dict = by_key.get('ips', {})
        supp: dict = by_key.get('ips_suppression', {})
        geo: dict = by_key.get('usg_geo', {}).get('ip_filtering') or {}
        dpi: dict = by_key.get('dpi', {})
        geo_desc: str = 'off'
        if geo.get('enabled'):
            geo_desc = f'{geo.get("action")} {geo.get("traffic_direction")}: ' \
                       f'{geo.get("countries")}'
        rows: List[Tuple[str, Any]] = [
            ('IPS mode', ips.get('ips_mode')),
            ('IPS networks', ', '.join(
                self._resolve_value(ips.get('enabled_networks') or [], netnames)
            ) or 'none'),
            ('IPS categories enabled', len(ips.get('enabled_categories') or [])),
            ('IPS suppression whitelist', ', '.join(sorted(
                f'{w.get("value")} ({w.get("mode")}, {w.get("direction")})'
                for w in supp.get('whitelist') or []
            )) or 'none'),
            ('IPS suppressed alerts', len(supp.get('alerts') or [])),
            ('Honeypot', 'on' if ips.get('honeypot_enabled') else 'off'),
            ('Ad blocking configurations', len(ips.get('ad_blocking_configurations') or [])),
            ('Geo IP filtering', geo_desc),
            ('DNS over HTTPS', by_key.get('doh', {}).get('state')),
            ('SSL inspection', by_key.get('ssl_inspection', {}).get('state')),
            ('DPI', f'enabled={dpi.get("enabled")} '
                    f'fingerprinting={dpi.get("fingerprintingEnabled")}'),
            ('DHCP snooping', by_key.get('global_switch', {}).get('dhcp_snoop')),
        ]
        return {
            label: {'sortkey': i, 'Setting': label, 'Value': value}
            for i, (label, value) in enumerate(rows)
        }

    @staticmethod
    def _network_for_ip(ip: str, networkconf: dict) -> Optional[str]:
        """Name of the network whose subnet contains ``ip``, if any."""
        for n in sorted(networkconf.values(), key=lambda x: str(x.get('name'))):
            try:
                if ip_address(ip) in ip_network(n.get('ip_subnet'), strict=False):
                    return n.get('name')
            except (ValueError, TypeError):
                continue
        return None

    def _do_client_tables(
        self, users: dict, netnames: Dict[str, str]
    ) -> Tuple[Dict[str, dict], Dict[str, dict]]:
        """
        Rows for the Client DNS Records and Client Network Overrides tables,
        from per-client settings in the ``user`` collection; each is keyed by
        client ID.
        """
        dns: Dict[str, dict] = {}
        overrides: Dict[str, dict] = {}
        for user_id, u in users.items():
            name: str = str(u.get('name', u.get('hostname')))
            mac: str = '``' + str(u.get('mac')) + '``'
            if u.get('local_dns_record'):
                dns[str(user_id)] = {
                    'sortkey': [str(u['local_dns_record']).lower(), str(user_id)],
                    'Record': u['local_dns_record'],
                    'Client': name,
                    'MAC': mac,
                    'IP': u.get('fixed_ip') or u.get('last_ip', ''),
                    'Enabled': u.get('local_dns_record_enabled'),
                }
            if u.get('virtual_network_override_enabled'):
                overrides[str(user_id)] = {
                    'sortkey': [name.lower(), str(user_id)],
                    'Client': name,
                    'MAC': mac,
                    'Network': self._resolve_value(
                        u.get('virtual_network_override_id', 'unknown'), netnames
                    ),
                }
        return dns, overrides

    def _do_traffic_rule(self, r: dict, networks: dict, client_macs: dict) -> dict:
        data = {
            'description': r['description'],
            'action': r['action'],
            'enabled': r['enabled'],
            '_targets': [],
            '_sources': [],
            'direction': r.get('traffic_direction', 'FROM/TO')
        }
        for t in r['target_devices']:
            if t['type'] == 'NETWORK':
                data['_targets'].append(networks[t['network_id']])
            elif t['type'] == 'CLIENT':
                data['_targets'].append(f'{client_macs.get(t["client_mac"], "unknown")} ({t["client_mac"]})')
            elif t['type'] == 'ALL_CLIENTS':
                data['_targets'].append('<All Clients>')
            else:
                raise NotImplementedError(
                'ERROR: traffic rule target_devices type of '
                f'"{t["type"]}" not implemented. Rule dict: {r}'
            )
        if r['matching_target'] == 'INTERNET':
            data['_sources'] = ['INTERNET']
        elif r['matching_target'] == 'LOCAL_NETWORK':
            data['_sources'] = [
                networks[x] for x in r['network_ids']
            ]
        elif r['matching_target'] == 'IP':
            for ip in r['ip_addresses']:
                tmp = ip['ip_or_subnet']
                if ip['ports'] or ip['port_ranges']:
                    tmp += '/' + ','.join([str(x) for x in ip['ports'] + ip['port_ranges']])
                data['_sources'].append(tmp)
        elif r['matching_target'] == 'DOMAIN':
            for dom in r['domains']:
                tmp = dom['domain']
                if dom['ports'] or dom['port_ranges']:
                    tmp += '/' + ','.join(
                        [str(x) for x in dom['ports'] + dom['port_ranges']])
                data['_sources'].append(tmp)
        else:
            raise NotImplementedError(
                'ERROR: traffic rule matching_target of '
                f'"{r["matching_target"]}" not implemented. Rule dict: {r}'
            )
        data['targets'] = ', '.join(data['_targets'])
        data['sources'] = ', '.join(data['_sources'])
        return data

    def _do_traffic_rules(self, rules: dict, networks: dict, client_macs: dict) -> Tuple[str, dict]:
        data = {}
        s = '\n## Traffic Rules\n\n'
        for k, r in sorted(rules.items()):
            data[str(r['_id'])] = self._do_traffic_rule(r, networks, client_macs)
            s += '* ' + f'``{r["description"]}``: (id {str(r["_id"])}) '
            s += self._sorted_dict_repr(
                data[str(r['_id'])], ignore_keys=['name', '_sources', '_targets']
            ) + '\n'
        return s, data

    def _github_anchor(self, heading: str) -> str:
        """
        Convert a markdown heading to a GitHub-compatible anchor link.
        GitHub converts headings to lowercase, replaces spaces with hyphens,
        and removes special characters.
        """
        import re
        # Convert to lowercase
        anchor = heading.lower()
        # Replace spaces with hyphens
        anchor = anchor.replace(' ', '-')
        # Remove special characters, keeping only alphanumeric and hyphens
        anchor = re.sub(r'[^a-z0-9\-]', '', anchor)
        # Remove consecutive hyphens
        anchor = re.sub(r'-+', '-', anchor)
        # Remove leading/trailing hyphens
        anchor = anchor.strip('-')
        return anchor

    @staticmethod
    def _version_tuple(v) -> Optional[tuple]:
        """
        Parse a version string like '7.2.123.16565' or 'v7.4.1+16850' into a
        comparable tuple. Returns None for unparseable input.
        """
        if v is None:
            return None
        s = str(v)
        if s.startswith('v'):
            s = s[1:]
        s = s.replace('+', '.')
        parts = []
        for p in s.split('.'):
            try:
                parts.append(int(p))
            except ValueError:
                parts.append(-1)
        return tuple(parts) if parts else None

    @classmethod
    def _normalize_fw_version(cls, v) -> Optional[str]:
        """
        Convert a unifi-firmware API version like 'v7.4.1+16850' to the same
        form devices report ('7.4.1.16850'). Pass-through for already-normalized
        values.
        """
        if v is None:
            return None
        s = str(v)
        if s.startswith('v'):
            s = s[1:]
        return s.replace('+', '.')

    def _fetch_firmware_data(self) -> dict:
        """
        Fetch the latest released firmware versions from the public Ubiquiti
        firmware API. Returns a dict mapping platform -> firmware entry, or an
        empty dict on any error. Failures are logged and tracked via
        ``self._firmware_fetch_failed`` so the rest of the backup can still
        complete normally.
        """
        logger.info('Fetching latest firmware versions from %s', self.FIRMWARE_API_URL)
        try:
            r = requests.get(
                self.FIRMWARE_API_URL,
                params=[
                    ('filter', 'eq~~product~~unifi-firmware'),
                    ('filter', 'eq~~channel~~release'),
                ],
                timeout=30,
            )
            r.raise_for_status()
            fw_list = r.json().get('_embedded', {}).get('firmware', [])
        except Exception as ex:
            logger.error(
                'Failed to fetch UniFi firmware data from %s: %s; '
                'continuing without available-version info.',
                self.FIRMWARE_API_URL, ex
            )
            self._firmware_fetch_failed = True
            return {}
        result = {fw['platform']: fw for fw in fw_list if 'platform' in fw}
        logger.debug('Fetched %d firmware entries', len(result))
        return result

    def _available_firmware_for_device(self, device: dict, firmware_map: dict) -> Optional[dict]:
        """
        Look up the latest available firmware for a device. Falls back to
        ``<model>V2``/``V3``/``V4`` if the platform key matching ``model``
        returns a different major version than the device is running (this
        handles e.g. UXG-Pro reporting model=UXGPRO but using UXGPROV2 firmware).
        """
        model = device.get('model')
        if not model or not firmware_map:
            return None
        fw = firmware_map.get(model)
        device_ver = self._version_tuple(device.get('version'))
        if fw is not None and device_ver:
            fw_ver = self._version_tuple(fw.get('version'))
            if fw_ver and fw_ver[0] != device_ver[0]:
                for suffix in ('V2', 'V3', 'V4'):
                    alt = firmware_map.get(model + suffix)
                    if not alt:
                        continue
                    alt_ver = self._version_tuple(alt.get('version'))
                    if alt_ver and alt_ver[0] == device_ver[0]:
                        return alt
        return fw

    def _annotate_devices_with_firmware(self, devices: dict, firmware_map: dict) -> None:
        """
        For each device, attach an ``_available_firmware`` key with the matched
        firmware-API entry (or None) and an ``_upgrade_available`` boolean.
        """
        for d in devices.values():
            fw = self._available_firmware_for_device(d, firmware_map)
            d['_available_firmware'] = fw
            if fw is None:
                d['_upgrade_available'] = None
                continue
            cur = self._version_tuple(d.get('version'))
            avail = self._version_tuple(fw.get('version'))
            d['_upgrade_available'] = (
                bool(cur and avail and avail > cur)
            )

    def _generate_toc(self, data: dict) -> str:
        """Generate a table of contents for the markdown summary."""
        toc = '\n## Table of Contents\n\n'
        
        # Add the main summary table sections
        for conf in self.MARKDOWN_SUMMARY_TABLES:
            if conf['collection'] not in data:
                continue
            toc += f'- [{conf["title"]}](#{self._github_anchor(conf["title"])})\n'
        
        # Add main sections
        sections = [
            'Devices',
            'Networks',
            'Firewall Groups',
            'Firewall Rules',
            'Traffic Rules',
            'Port Profiles',
            'Port Forwarding',
            'Settings',
            'Users (Clients) with Fixed IPs',
            'WLAN Configs',
            'WLAN Groups'
        ]
        
        for section in sections:
            toc += f'- [{section}](#{self._github_anchor(section)})\n'
            
            # Add device subsections
            if section == 'Devices':
                for d in sorted(data['device'].values(), key=lambda x: x.get('name', '').lower()):
                    device_name = d.get('name', 'Unknown')
                    toc += f'  - [{device_name}](#{self._github_anchor(device_name)})\n'
        
        # Add WireGuard Users if they exist
        if 'wireguard_user' in data:
            toc += f'- [WireGuard Users](#{self._github_anchor("WireGuard Users")})\n'
        
        toc += '\n'
        return toc

    def _generate_md_summary(self, data: dict) -> str:
        data['__ports'] = {}
        data['__fixedip'] = {}
        data['__devices'] = {}
        data['__traffic_rules'] = {}
        networks = {}
        clients: Dict[str, dict] = data.get('user', {})
        netnames: Dict[str, str] = {
            str(k): str(n.get('name')) for k, n in data['networkconf'].items()
        }
        zones: Dict[str, str] = {
            str(k): str(z.get('name', k))
            for k, z in data.get('firewall_zone', {}).items()
        }
        apgroups: Dict[str, str] = {
            str(k): str(g.get('name')) for k, g in data.get('apgroup', {}).items()
        }
        # names for anything a firewall policy can point at: networks,
        # firewall groups (IP and port lists) and client MACs
        policy_names: Dict[str, str] = dict(netnames)
        policy_names.update({
            str(k): str(g.get('name')) for k, g in data['firewallgroup'].items()
        })
        policy_names.update({
            str(u['mac']).lower(): str(u.get('name', u.get('hostname')))
            for u in clients.values()
            if u.get('mac') and u.get('name', u.get('hostname'))
        })
        data['__firewall_zones'] = self._do_firewall_zones(
            data.get('firewall_zone', {}), data['networkconf']
        )
        data['__firewall_policies'] = self._do_firewall_policies(
            data.get('firewall_policy', {}), zones, policy_names
        )
        data['__security'] = self._do_security(data['setting'], netnames)
        if '__predefined_firewall_policies' in data:
            data['__firewall_zone_defaults'] = self._do_zone_defaults(
                data['__predefined_firewall_policies'], zones
            )
        data['__client_dns'], data['__network_overrides'] = \
            self._do_client_tables(clients, netnames)
        s = '\n## Devices\n'
        for d in data['device'].values():
            fw = d.get('_available_firmware')
            avail_ver = self._normalize_fw_version(fw.get('version')) if fw else None
            upgrade = d.get('_upgrade_available')
            if avail_ver is None:
                avail_cell = '?'
            elif upgrade:
                avail_cell = f'{avail_ver} (upgrade available)'
            else:
                avail_cell = avail_ver
            data['__devices'][d.get("name")] = {
                'sortkey': d.get("name", '').lower(),
                'name': f'[{d.get("name")}](#{d.get("name")})',
                'ip': d['ip'],
                'type': d['type'],
                'model': d['model'],
                'mac': '``' + d['mac'] + '``',
                'version': d.get('version', ''),
                'available': avail_cell,
            }
            s += f'\n### {d.get("name")}\n\nip={d["ip"]} type={d["type"]} ' \
                 f'model={d["model"]} serial={d.get("serial")} mac=``{d["mac"]}``\n\n'
            s += f'* version={d["version"]} ' \
                 f'kernel_version={d.get("kernel_version", "n/a")}\n'
            if fw is not None:
                fw_platform = fw.get('platform', d.get('model', '?'))
                upgrade_note = ' (upgrade available)' if upgrade else ''
                s += f'* latest available version={avail_ver}' \
                     f' (platform={fw_platform}, channel={fw.get("channel", "release")})' \
                     f'{upgrade_note}\n'
            else:
                s += '* latest available version: unknown ' \
                     '(no firmware-API match for model)\n'
            s += f'* adopted={d["adopted"]} ' \
                 f'adoption_completed={d["adoption_completed"]} id={d["_id"]}\n'
            if 'provisioned_at' in d:
                s += f'* Provisioned at {d["provisioned_at"]}\n'
            s += f'* Network config: type={d["config_network"]["type"]} ' \
                 f'ip={d["config_network"].get("ip", "n/a")}\n'
            if 'last_uplink' in d:
                lu = d['last_uplink']
                s += f'* Last Uplink: port_idx={lu.get("port_idx", "unknown")} ' \
                     f'type={lu["type"]} uplink_mac={lu["uplink_mac"]} ' \
                     f'uplink_remote_port=' \
                     f'{lu.get("uplink_remote_port", "n/a")}\n'
            if 'ethernet_table' in d:
                s += '* Ethernet Table:\n'
                for e in sorted(d['ethernet_table'], key=lambda x: x['name']):
                    s += f'\t* {e["name"]} / port {e.get("num_port", "n/a")} ' \
                         f'/ ``{e["mac"]}``\n'
            if 'port_table' in d:
                s += '* Port Table:\n'
                for p in sorted(d['port_table'], key=lambda x: x['port_idx']):
                    s += f'\t* port_idx ``{p["port_idx"]}`` '
                    s += self._sorted_dict_repr(p, ignore_keys=['port_idx'])
                    s += '\n'
                    if d['type'] not in ['usw', 'usg', 'uxg']:
                        continue
                    try:
                        data['__ports'][f'{d["name"]} / {p["port_idx"]}'] = {
                            'Device / Port': f'{d["name"]} / {p["port_idx"]}',
                            'sortkey': f'{d["name"]} / {p["port_idx"]:04}'.lower(),
                            'PoE Enabled': 'yes' if p.get('port_poe', False) else '',
                            'PoE Active': 'yes' if p.get('poe_good', False) else '',
                            'Speed': p.get('speed'),
                            'Name': '',
                            'VLAN(s)': '',
                        }
                    except KeyError as ex:
                        logger.error(
                            'ERROR: KeyError %s while processing port %s of device: %s',
                            ex, p['port_idx'],
                            json.dumps(d, indent=4, sort_keys=True, cls=MagicJSONEncoder)
                        )
                        raise
            if 'port_overrides' in d:
                s += '* Port Overrides:\n'
                for p in sorted(d['port_overrides'], key=lambda x: x['port_idx']):
                    if 'name' not in p:
                        p['name'] = f'Port {p["port_idx"]}'
                    s += f'\t* port_idx=``{p["port_idx"]}`` name=``{p["name"]}`` '
                    if 'portconf_id' in p:
                         s += f'config=``{data["portconf"][p["portconf_id"]]["name"]}`` '
                    s += self._sorted_dict_repr(
                        p, ignore_keys=['port_idx', 'name', 'portconf_id', 'port_security_mac_address']
                    )
                    s += '\n'
                    portkey = f'{d["name"]} / {p["port_idx"]}'
                    if portkey not in data['__ports']:
                        data['__ports'][portkey] = {}
                    data['__ports'][portkey]['Name'] = p['name']
                    if d['type'] not in ['usw', 'usg']:
                        continue
                    data['__ports'][portkey]['VLAN(s)'] = ''
                    if 'portconf_id' in p:
                        data['__ports'][portkey]['VLAN(s)'] = f'Profile ``{data["portconf"][p["portconf_id"]]["name"]}``'
                    elif p.get('forward') == 'all':
                        data['__ports'][portkey]['VLAN(s)'] = 'ALL'
                    elif p.get('forward') == 'native':
                        data['__ports'][portkey]['native_networkconf_id'] = p['native_networkconf_id']
            s += '\n'
        s += '\n## Networks\n\n'
        for r in sorted(
            data['networkconf'].values(), key=lambda x: x['name']
        ):
            netname = f'``{r["name"]}``'
            if 'ip_subnet' in r:
                netname += ' ' + r['ip_subnet']
            if 'networkgroup' in r:
                netname += ' (' + r['networkgroup'] + ')'
            if 'vlan' in r:
                netname += f' VLAN {r["vlan"]}'
            networks[str(r['_id'])] = netname
            s += '* ' + netname + ': ' + self._sorted_dict_repr(
                self._resolve_ids(r, {'firewall_zone_id': zones}),
                ignore_keys=['name', 'ip_subnet', 'networkgroup']
            ) + '\n'
        s += '\n## Firewall Groups\n\n'
        for g in sorted(data['firewallgroup'].values(), key=lambda x: x['name']):
            s += f'* ``{g["name"]}`` {g["group_type"]} (id {g["_id"]}) ' \
                 f'members: {g["group_members"]}\n'
        s += '\n## Firewall Rules\n\n'
        zbf: List[dict] = [
            x for x in data.get('site_feature_migration', {}).values()
            if x.get('feature') == 'ZONE_BASED_FIREWALL'
        ]
        if zbf:
            migrated: str = datetime.fromtimestamp(
                min(x['timestamp'] for x in zbf) / 1000, timezone.utc
            ).strftime('%Y-%m-%d %H:%M:%S UTC')
            s += f'Zone-based firewall: enabled (migrated {migrated}). ' \
                 'See the Firewall Zones and Firewall Policies tables; ' \
                 'legacy rules, if any, are listed below.\n\n'
        else:
            s += 'Zone-based firewall: not enabled.\n\n'
        for r in sorted(
            data['firewallrule'].values(),
            key=lambda x: (str(x['ruleset']), str(x['rule_index']))
        ):
            s += f'* ``{r["ruleset"]} {r["rule_index"]}`` "{r["name"]}": '
            s += self._sorted_dict_repr(
                r, ignore_keys=['ruleset', 'rule_index', 'name', 'site_id']
            ) + '\n'
        if 'traffic_rule' in data:
            client_macs = {
                x['mac']: x.get('name', x.get('hostname')) for x in data['user'].values()
            }
            tmp, data['__traffic_rules'] = self._do_traffic_rules(data['traffic_rule'], networks, client_macs)
            s += tmp
        s += '\n## Port Profiles\n\n'
        for r in sorted(
            data['portconf'].values(), key=lambda x: x['name']
        ):
            s += f'* ``{r["name"]}``'
            s += ': ' + self._sorted_dict_repr(
                self._resolve_ids(r, {
                    x: netnames for x in [
                        'native_networkconf_id', 'voice_networkconf_id',
                        'excluded_networkconf_ids', 'tagged_networkconf_ids'
                    ]
                }),
                ignore_keys=['name', 'site_id']
            ) + '\n'
        s += '\n## Port Forwarding\n\n'
        for r in sorted(
            data['portforward'].values(), key=lambda x: x['name']
        ):
            s += f'* ``{r["name"]}``'
            s += ': ' + self._sorted_dict_repr(
                r, ignore_keys=['name', 'site_id']
            ) + '\n'
        s += '\n## Settings\n\n'
        for r in sorted(
                data['setting'].values(), key=lambda x: x['key']
        ):
            s += f'* ``{r["key"]}`` ({r["_id"]}): '
            if r['key'] == 'ips':
                r = self._resolve_ids(r, {'enabled_networks': netnames})
                # changes whenever an alert fires; it isn't configuration
                r.pop('last_alert_id', None)
            elif r['key'] == 'mdns':
                r = self._resolve_ids(r, {'enabled_for_network_ids': netnames})
                if not r.get('enabled_for_network_ids'):
                    r['enabled_for_network_ids'] = 'none'
            s += self._sorted_dict_repr(
                r, ignore_keys=['name', '_id']
            ) + '\n'
        s += '\n## Users (Clients) with Fixed IPs\n\n'
        users = [x for x in data['user'].values() if x.get('fixed_ip', '') != '']
        for r in sorted(users, key=lambda x: _ip_sort_key(x['fixed_ip'])):
            net = data["networkconf"].get(
                r.get('network_id'), {}
            ).get('name', r.get('network_id'))
            if net is None:
                # no network on the client; use the one the IP belongs to
                net = self._network_for_ip(
                    r['fixed_ip'], data['networkconf']
                ) or 'unknown'
            s += f'* ``{r["fixed_ip"]}`` "{r.get("name", r.get("hostname"))}" ' \
                 f'``{r["mac"]}`` (network={net} use_fixedip={r["use_fixedip"]}'
            tmpfixed = {
                'IP': r['fixed_ip'],
                'Name': r.get("name", r.get("hostname")),
                'MAC': '``' + r['mac'] + '``',
                'Network': net,
                'WLAN': '',
                'Enforced': 'yes' if r.get('use_fixedip') else 'no',
                'ipaddr': r['fixed_ip']
            }
            if 'wlanconf_id' in r:
                tmpfixed['WLAN'] = data['wlanconf'].get(
                    r['wlanconf_id'], {}
                ).get('name', r['wlanconf_id'])
                s += f' wlanconf={tmpfixed["WLAN"]}'
            s += ')\n'
            data['__fixedip'][r['fixed_ip']] = tmpfixed
        s += '\n## WLAN Configs\n\n'
        for r in sorted(
                data['wlanconf'].values(), key=lambda x: x['name']
        ):
            s += f'* ``{r["name"]}`` ({r["_id"]}): '
            s += self._sorted_dict_repr(
                self._resolve_ids(r, {
                    'networkconf_id': netnames, 'ap_group_ids': apgroups
                }),
                ignore_keys=['name', '_id', 'x_passphrase', 'x_iapp_key']
            ) + '\n'
        s += '\n## WLAN Groups\n\n'
        for r in sorted(
                data['wlangroup'].values(), key=lambda x: x['name']
        ):
            s += f'* ``{r["name"]}`` ({r["_id"]}): '
            s += self._sorted_dict_repr(
                r, ignore_keys=['name', '_id']
            ) + '\n'
        if 'wireguard_user' in data:
            s += '\n## WireGuard Users\n\n'
            for r in sorted(
                data['wireguard_user'].values(), key=lambda x: x['name']
            ):
                s += f'* ``{r["name"]}`` {r["interface_ip"]} ({r["_id"]}): '
                s += self._sorted_dict_repr(
                    self._resolve_ids(r, {'networkconf_id': netnames}),
                    ignore_keys=['name', '_id']
                ) + '\n'
        # some of this is calculated, so we prepend it...
        prefix: str = '# UniFi controller configuration summary\n'
        
        # Add table of contents
        prefix += self._generate_toc(data)
        
        for x in data['__ports'].values():
            if 'native_networkconf_id' in x:
                x['VLAN(s)'] = networks[x['native_networkconf_id']]
        for conf in self.MARKDOWN_SUMMARY_TABLES:
            if conf['collection'] not in data:
                continue
            prefix += f'\n## {conf["title"]}\n\n'
            rows = []
            fields: List[str] = conf['fields'] or [
                k for k in next(iter(data[conf['collection']].values()), {})
                if k != 'sortkey'
            ]
            if conf.get('sort_ip'):
                sort_key = lambda x: _ip_sort_key(x[conf['sort']])
            else:
                sort_key = lambda x: x[conf['sort']]
            for item in sorted(
                data[conf['collection']].values(),
                key=sort_key
            ):
                rows.append([item.get(x) for x in fields])
            prefix += tabulate(
                rows, headers=fields, tablefmt='github'
            ) + '\n'
        return prefix + s

    def run(self, fpath=None):
        if fpath:
            logger.info('Using existing backup at: %s', fpath)
        else:
            fpath = self.download_backup()
        logger.debug('Decrypting broken zip file...')
        zip_bytes = self.decrypt_file(fpath)
        broken_zip_path = mkstemp(suffix='.zip')[1]
        with open(broken_zip_path, 'wb') as fh:
            fh.write(zip_bytes)
        logger.debug('Wrote broken zip file to: %s', broken_zip_path)
        try:
            fixed_zip_path = mkstemp(suffix='.zip')[1]
            logger.debug('Running zip -FF')
            proc = subprocess.run(
                [
                    'bash', '-c',
                    f'yes | zip -FF {broken_zip_path} --out {fixed_zip_path}'
                ]
            )
            logger.debug('zip -FF exited %d', proc.returncode)
            assert proc.returncode == 0
        finally:
            logger.debug('Removing %s', broken_zip_path)
            os.unlink(broken_zip_path)
        try:
            logger.debug('Opening zip file: %s', fixed_zip_path)
            with ZipFile(fixed_zip_path, 'r') as zfile:
                files = zfile.namelist()
                for f in ['system.properties', 'format', 'version']:
                    if f not in files:
                        continue
                    content = zfile.read(f)
                    logger.info(f'Read: {f}')
                    with open(
                        os.path.join(self.outdir, os.path.basename(f)), 'wb'
                    ) as fh:
                        fh.write(content)
                        logger.debug('Wrote: %s', os.path.basename(f))
                for f in ['db.gz']:
                    if f not in files:
                        continue
                    content = zfile.read(f)
                    logger.info(f'Read: {f}')
                    decompressed = gzip.decompress(content)
                    rows = bson.decode_all(decompressed)
                    result = {}
                    curr_coll = None
                    for row in rows:
                        if len(row.keys()) == 2 and 'collection' in row.keys():
                            curr_coll = row['collection']
                            result[curr_coll] = {}
                            continue
                        result[curr_coll][str(row['_id'])] = row
                    logger.debug('Decoded %d collections: %s', len(result.keys()), sorted(list(result.keys())))
                    if 'device' in result:
                        firmware_map = self._fetch_firmware_data()
                        self._annotate_devices_with_firmware(
                            result['device'], firmware_map
                        )
                    if self._v2_firewall_policies is not None:
                        # hits and last_hit are counters, not configuration
                        result['__predefined_firewall_policies'] = {
                            str(x.get('_id')): {
                                k: v for k, v in x.items()
                                if k not in ('hits', 'last_hit')
                            }
                            for x in self._v2_firewall_policies
                            if x.get('predefined')
                        }
                    try:
                        with open(os.path.join(self.outdir, f'{f}.md'), 'w') as fh:
                            fh.write(self._generate_md_summary(result))
                        logger.debug('Wrote: %s.md', f)
                    finally:
                        # Dump individual collection files if requested
                        if self.dump_all_collections:
                            for coll_name, coll_data in result.items():
                                if coll_name not in self.IGNORE_COLLECTIONS:
                                    coll_file = os.path.join(self.outdir, f'{coll_name}.json')
                                    with open(coll_file, 'w') as fh:
                                        fh.write(json.dumps(
                                            coll_data, cls=MagicJSONEncoder, sort_keys=True, indent=4
                                        ))
                                    logger.debug('Wrote: %s', coll_file)
                        for k in self.IGNORE_COLLECTIONS:
                            result.pop(k, None)
                        with open(os.path.join(self.outdir, f'{f}.json'), 'w') as fh:
                            fh.write(json.dumps(
                                result, cls=MagicJSONEncoder, sort_keys=True, indent=4
                            ))
                        logger.debug('Wrote: %s.json', f)
        finally:
            logger.debug('Remove %s', fixed_zip_path)
            os.unlink(fixed_zip_path)
        if self._firmware_fetch_failed:
            logger.error(
                'Backup completed, but firmware-version lookup failed; '
                'exiting with non-zero status.'
            )
            raise SystemExit(2)

    def decrypt_file(self, fpath):
        with open(fpath, 'rb') as in_file:
            cipher = AES.new(self.KEY, AES.MODE_CBC, self.IV)
            return cipher.decrypt(in_file.read())

    def download_backup(self):
        self._baseurl: str = os.environ['UNIFI_URL']
        self._username: str = os.environ['UNIFI_USER']
        self._passwd: str = os.environ['UNIFI_PASS']
        logger.info(
            'Got creds for user %s on %s', self._username, self._baseurl
        )
        cookies = self.get_cookies(
            self._baseurl, self._username, self._passwd
        )
        try:
            logger.info('Getting list of backups')
            r = requests.post(
                urljoin(self._baseurl, '/api/s/default/cmd/backup'),
                json={'cmd': "list-backups"},
                cookies=cookies, verify=False
            )
            logger.debug(
                'Request to /api/s/default/cmd/backup returned HTTP %d '
                'with headers %s and content: %s', r.status_code,
                r.headers, r.text
            )
            r.raise_for_status()
            j = r.json()
            assert j['meta']['rc'] == 'ok'
            assert len(j['data']) > 0
            latest = sorted(j['data'], key=lambda x: x['datetime'])[-1]
            dt = parse(latest['datetime']).replace()
            age = datetime.now(get_localzone()) - dt
            if age > timedelta(days=1, hours=5):
                logger.critical('ERROR: newest backup is %s old' % age)
                raise SystemExit(1)
            else:
                logger.debug('Newest backup is %s old' % age)
            dl_url = urljoin(
                self._baseurl, '/dl/autobackup/%s' % latest['filename']
            )
            logger.info('Downloading: %s' % dl_url)
            r = requests.get(dl_url, cookies=cookies, verify=False)
            r.raise_for_status()
            with open(self.destpath + '.tmp', 'wb') as fh:
                fh.write(r.content)
            logger.info('Written to: %s', self.destpath + '.tmp')
            fsize = os.stat(self.destpath + '.tmp').st_size
            if fsize != latest['size']:
                logger.critical(
                        'ERROR: Downloaded file size (%d) does not match '
                        'API (%d)' % (fsize, latest['size'])
                )
                raise SystemExit(1)
            logger.debug(
                'Downloaded file matches size reported by API; '
                'removing .tmp'
            )
            os.rename(self.destpath + '.tmp', self.destpath)
            self._v2_firewall_policies = self._fetch_v2_firewall_policies(
                self._baseurl, cookies
            )
        finally:
            logger.debug('Logging out from controller...')
            r = requests.get(
                urljoin(self._baseurl, '/logout'), cookies=cookies, verify=False
            )
            r.raise_for_status()
        return self.destpath

    def _fetch_v2_firewall_policies(
        self, baseurl: str, cookies: Any
    ) -> Optional[List[dict]]:
        """
        Get all zone-based firewall policies from the controller's v2 API.
        Unlike the backup, this includes the predefined policies (each zone
        pair's default action, return-traffic allows and built-ins). The API
        is undocumented, so any failure is logged and None is returned; the
        backup carries on without the predefined policies.
        """
        url: str = urljoin(baseurl, '/v2/api/site/default/firewall-policies')
        logger.info('Getting firewall policies from: %s', url)
        try:
            r = requests.get(url, cookies=cookies, verify=False, timeout=60)
            r.raise_for_status()
            policies: Any = r.json()
            if not isinstance(policies, list) or not all(
                isinstance(x, dict) for x in policies
            ):
                raise ValueError('response is not a list of objects')
        except Exception as ex:
            logger.warning(
                'Failed to get firewall policies from %s: %s; continuing '
                'without predefined firewall policies.', url, ex
            )
            return None
        logger.debug('Got %d firewall policies', len(policies))
        return policies

    def get_cookies(self, baseurl, username, password):
        url = urljoin(baseurl, '/api/login')
        logger.info('Logging in to controller via: %s' % url)
        r = requests.post(
            url, json={'username': username, 'password': password}, verify=False
        )
        r.raise_for_status()
        return r.cookies


def set_log_info():
    """set logger level to INFO"""
    set_log_level_format(logging.INFO,
                         '%(asctime)s %(levelname)s:%(name)s:%(message)s')


def set_log_debug():
    """set logger level to DEBUG, and debug-level output format"""
    set_log_level_format(
        logging.DEBUG,
        "%(asctime)s [%(levelname)s %(filename)s:%(lineno)s - "
        "%(name)s.%(funcName)s() ] %(message)s"
    )


def set_log_level_format(level, format):
    """
    Set logger level and format.

    :param level: logging level; see the :py:mod:`logging` constants.
    :type level: int
    :param format: logging formatter format string
    :type format: str
    """
    formatter = logging.Formatter(fmt=format)
    logger.handlers[0].setFormatter(formatter)
    logger.setLevel(level)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description='UniFi backup')
    p.add_argument('-f', '--file', dest='fpath', type=str, default=None,
                   help='Existing file to decrypt')
    p.add_argument('-o', '--outdir', dest='outdir', type=str,
                   default=os.getcwd(),
                   help='output directory (default: PWD)')
    p.add_argument('-v', '--verbose', dest='verbose', action='store_true',
                   default=False, help='debug-level output.')
    p.add_argument('-O', '--outfile', dest='outfile', type=str,
                   default='/root/unifi-autobackup.unf',
                   help='Output file; default: /root/unifi-autobackup.unf')
    p.add_argument('-D', '--dump-all-collections', dest='dump_all_collections',
                   action='store_true', default=False,
                   help='Dump each collection to a separate JSON file')
    args = p.parse_args(sys.argv[1:])
    if args.verbose:
        set_log_debug()
    else:
        set_log_info()
    UniFiBackup(args.outdir, args.outfile, args.dump_all_collections).run(fpath=args.fpath)
