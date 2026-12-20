"""Extract legacy cloud story IDs and verify Story2 bindings from local assets.

Copies identifiers and source hashes only. Story text, images, audio and VN
scripts stay in the supplied AppData directory.
"""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path


def integer(value):
    if type(value) is not int or not 0 <= value < (1 << 31):
        raise ValueError('Expected nonnegative int32 story identifier.')
    return value


def extract(app_data):
    root = Path(app_data)
    sources, paths, entries, keys = [], [], [], {}
    nodes = {}

    def read(relative):
        raw = (root / relative).read_bytes()
        sources.append({'path': relative, 'size': len(raw),
                        'sha256': hashlib.sha256(raw).hexdigest()})
        return json.loads(raw.decode('utf-8-sig'))

    document = read('app-data/story/paths')
    if not isinstance(document.get('paths'), list):
        raise ValueError('Expected legacy paths array.')
    for path in document['paths']:
        major = integer(path['main'])
        kind = integer(path['storyType'])
        folder = 'side' if kind in (1, 3) else 'main'
        relative = f'app-data/story/{folder}/entries_{major}'
        rows = read(relative)['entries']
        if not isinstance(rows, list):
            raise ValueError('Expected story entries array.')
        paths.append({'ma': major, 'storyType': kind, 'act': integer(path['act']),
                      'source': relative, 'entries': len(rows)})
        for entry in rows:
            minor = integer(entry['minor'])
            key = (major, minor)
            if key in keys:
                raise ValueError(f'Ambiguous duplicate story ID {key}.')
            if entry['storyType'] not in ('nvl', 'vn'):
                raise ValueError('Unsupported story entry type.')
            prefix = entry.get('alternatePrefix', '')
            suffix = entry.get('alternateSuffix', '')
            if not isinstance(prefix, str) or not isinstance(suffix, str):
                raise ValueError('Expected string story node aliases.')
            node = (prefix or str(major)) + '-' + (suffix or str(minor))
            if node in nodes and nodes[node] != key:
                raise ValueError(f'Ambiguous Story2 alias {node}.')
            nodes[node] = key
            keys[key] = {'ma': major, 'mi': minor}
            entries.append({'ma': major, 'mi': minor, 'node': node,
                            'storyType': entry['storyType'], 'source': relative,
                            **{name: entry[name] for name in (
                                'storyData', 'requiredPurchase', 'requiredPurchaseAlternate',
                                'requiredMinor', 'clearSongId', 'clearCharaId',
                                'additionalRequires', 'requirementAnomalyId', 'unlockedSongId',
                                'mapId', 'hiddenFromCount', 'blockReadingUntilPrevRead')
                               if name in entry}})
    ordering = read('app-data/story2/ordering')['ordering']
    groups = []
    for act in ordering:
        for group in act['paths']:
            bindings = []
            for node in group['nodes']:
                if node not in nodes:
                    raise ValueError(f'Unresolved Story2 node {node}.')
                major, minor = nodes[node]
                bindings.append({'node': node, 'ma': major, 'mi': minor})
            groups.append({'act': integer(act['act']), 'path': integer(group['path']),
                           'type': group['type'], 'bindings': bindings})
    catalog = {'schema': 1, 'entries': list(keys.values()), 'sources': sources}
    evidence = {'paths': paths, 'entries': entries, 'groups': groups,
                'sources': sources, 'legacy_entry_count': len(keys),
                'ordering_group_count': len(groups), 'unresolved_nodes': [],
                'scope': 'Supplied AppData snapshot; binary loader compatibility does not establish release identity.'}
    return catalog, evidence


def vn_inventory(app_data):
    """Lex command names without copying narrative or executing a script."""
    root = Path(app_data) / 'app-data/story/vn'
    manifest = (root / 'vns').read_bytes()
    listed = [line.strip() for line in manifest.decode('utf-8-sig').splitlines() if line.strip()]
    actual = sorted(path.name for path in root.glob('*.vns'))
    if sorted(listed) != actual or len(set(listed)) != len(listed):
        raise ValueError('VN manifest does not match supplied scripts.')
    sources, total = [], Counter()
    for name in actual:
        raw = (root / name).read_bytes()
        quoted, escaped = False, False
        counts, locations = Counter(), []
        for number, line in enumerate(raw.decode('utf-8-sig').splitlines(), 1):
            if not quoted:
                stripped = line.lstrip()
                if stripped and not stripped.startswith(('#', '//')):
                    command = stripped.split(maxsplit=1)[0]
                    if not command.replace('_', '').isalpha():
                        raise ValueError(f'Unrecognized command boundary at {name}:{number}.')
                    counts[command] += 1
                    locations.append({'line': number, 'command': command})
            for char in line:
                if escaped:
                    escaped = False
                elif char == '\\':
                    escaped = True
                elif char == '"':
                    quoted = not quoted
            escaped = False
        if quoted:
            raise ValueError(f'Unclosed quotation in {name}.')
        total.update(counts)
        sources.append({'path': name, 'size': len(raw),
                        'sha256': hashlib.sha256(raw).hexdigest(),
                        'counts': dict(counts), 'commands': locations})
    return {'scope': 'Lexical command inventory only; escaped multiline double quotes tracked. No narrative, argument grammar or script execution included.',
            'manifest': {'path': 'vns', 'sha256': hashlib.sha256(manifest).hexdigest()},
            'files': len(sources), 'script_stems': len({n.rsplit('_', 1)[0] for n in actual}),
            'counts': dict(total), 'sources': sources}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app-data', required=True)
    parser.add_argument('--output')
    parser.add_argument('--evidence')
    parser.add_argument('--vn-inventory', help='Write command names, line locations and hashes only.')
    args = parser.parse_args()
    if args.vn_inventory:
        evidence = vn_inventory(args.app_data)
        Path(args.vn_inventory).write_text(json.dumps(evidence, indent=2) + '\n', encoding='utf-8')
        print(f"{evidence['files']} VN files; {evidence['script_stems']} stems; {len(evidence['counts'])} command names")
        return
    if not args.output or not args.evidence:
        parser.error('--output and --evidence are required for story catalog extraction')
    catalog, evidence = extract(args.app_data)
    output = Path(args.output)
    output.write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')
    evidence['catalog_sha256'] = hashlib.sha256(output.read_bytes()).hexdigest()
    Path(args.evidence).write_text(json.dumps(evidence, indent=2) + '\n', encoding='utf-8')
    print(f"{len(catalog['entries'])} legacy entries; {len(evidence['groups'])} Story2 groups; "
          f"{len(catalog['sources'])} hashed sources; 0 unresolved nodes")


if __name__ == '__main__':
    main()
