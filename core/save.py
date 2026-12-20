import json
import math
from functools import lru_cache
from pathlib import Path
from time import time

from .config_manager import Config
from .constant import Constant
from .error import ArcError, InputError, NoData
from .sql import UserKVTable
from .util import md5


CHALLENGE_PAIRS = tuple(Constant.FINALE_SWITCH[:64])
FLAG_PAIRS = tuple(Constant.FINALE_SWITCH[64:71]) + (
    tuple(reversed(Constant.FINALE_SWITCH[71])),)
FINALE_SONG_IDS = ('infinitestrife', 'worldender', 'pentiment', 'arcanaeden', 'testify')
FINALE_SEAL_UNLOCK_KEYS = tuple(
    f'{song_id}|{difficulty}|101'
    for song_id in FINALE_SONG_IDS for difficulty in range(4))


def full_unlock_finale_state(value: str) -> str:
    """Complete known challenges; preserve other flags and unknown formats."""
    if value:
        parts = value.split('|')
        if len(parts) != 75 or parts[-1] != '1337':
            return value
        try:
            numbers = [int(part) for part in parts[:-1]]
        except ValueError:
            return value
        if not 0 <= numbers[0] <= 4 or not 0 <= numbers[1] <= 100:
            return value
        for number, pair in zip(numbers[2:], CHALLENGE_PAIRS + FLAG_PAIRS):
            if not -(1 << 31) <= number < (1 << 32) or number & 0xffffffff not in pair:
                return value
    else:
        parts = ['0', '100'] + [str(pair[1]) for pair in CHALLENGE_PAIRS]
        parts += [str(pair[0 if i < 3 else 1]) for i, pair in enumerate(FLAG_PAIRS)]
        parts += ['1337']

    parts[1] = '100'
    parts[2:66] = [str(pair[1]) for pair in CHALLENGE_PAIRS]
    parts[68] = str(FLAG_PAIRS[2][1])
    return '|'.join(parts)


INSIGHT_SONG_CODES = {
    'balor': 1,
    'dreadarea': 2,
    'un': 3,
    'rivenpilgrim': 4,
    'cataclysmcry': 5,
    'arghena': 6,
}


def is_challenge_state_key(key):
    parts = key.split('|')
    return (len(parts) == 3 and parts[2] == '102') or (
        len(parts) == 2 and parts[0].endswith('_challenge'))


def full_unlock_insight_chain(rows):
    """Fill known chain slots, preserving valid assignments and row metadata.

    Unknown codes or legacy two-component aliases leave that difficulty
    untouched. Other staged challenges and local preferences are untouched.
    Caller has already applied the client's last-entry-wins deduplication.
    """
    by_key = {row['unlock_key']: row for row in rows}
    known_codes = set(INSIGHT_SONG_CODES.values())
    for difficulty in range(4):
        keys = [f'deinosphaineinChallenge{slot}_challenge|{difficulty}|102'
                for slot in range(1, 7)]
        if any(key.rsplit('|', 1)[0] in by_key for key in keys):
            continue
        values = [by_key[key]['complete'] if key in by_key else 0 for key in keys]
        if any(type(value) is not int or value not in known_codes | {0}
               for value in values):
            continue

        used = set()
        pending = []
        for index, value in enumerate(values[:5]):
            if value and value not in used:
                used.add(value)
            else:
                pending.append(index)
        available = iter(sorted(known_codes - used))
        for index in pending:
            values[index] = next(available)
        if values[5] == 0:
            values[5] = INSIGHT_SONG_CODES['arghena']

        for key, value in zip(keys, values):
            if key in by_key:
                by_key[key]['complete'] = value
            else:
                row = {'unlock_key': key, 'complete': value}
                rows.append(row)
                by_key[key] = row


def _unlock_integer(value):
    if type(value) is not int or not -(1 << 31) <= value < (1 << 31):
        raise ValueError('Expected signed int32.')
    return value


def _unlock_identifier(value):
    if not isinstance(value, str) or not value or '|' in value:
        raise ValueError('Invalid song identifier.')
    return value


@lru_cache(maxsize=4)
def _compile_unlock_catalog(text):
    document = json.loads(text)
    if not isinstance(document, dict) or not isinstance(document.get('unlocks'), list):
        raise ValueError('Expected unlocks array.')
    targets = {}

    def conditions(rows, song, difficulty, depth=0):
        if not isinstance(rows, list) or depth > 32:
            raise ValueError('Invalid condition tree.')
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('Expected condition object.')
            kind = _unlock_integer(row.get('type'))
            if kind == 4:
                conditions(row.get('conditions'), song, difficulty, depth + 1)
                continue
            if kind == 0:
                _unlock_integer(row.get('credit'))
                key, target = f'{song}|{difficulty}|0', 1
            elif kind == 3:
                required_song = _unlock_identifier(row.get('song_id'))
                required_difficulty = _unlock_integer(row.get('song_difficulty'))
                _unlock_integer(row.get('grade'))
                target = max(0, _unlock_integer(row.get('times')))
                key = f'{song}|{difficulty}|3|{required_song}|{required_difficulty}'
            else:
                continue
            targets[key] = max(targets.get(key, 0), target)

    for row in document['unlocks']:
        if not isinstance(row, dict):
            raise ValueError('Expected unlock row object.')
        song = _unlock_identifier(row.get('songId'))
        difficulty = _unlock_integer(row.get('ratingClass'))
        if not 0 <= difficulty <= 4:
            raise ValueError('Unsupported chart difficulty.')
        conditions(row.get('conditions'), song, difficulty)
    return tuple(targets.items())


def load_unlock_catalog(path):
    if not path:
        return ()
    try:
        return _compile_unlock_catalog(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        raise InputError('Invalid configured unlock catalog.') from None


@lru_cache(maxsize=4)
def _compile_story_catalog(text):
    document = json.loads(text)
    if (not isinstance(document, dict) or type(document.get('schema')) is not int
            or document['schema'] != 1 or not isinstance(document.get('entries'), list)):
        raise ValueError('Invalid story catalog schema.')
    keys = {}
    for row in document['entries']:
        if not isinstance(row, dict):
            raise ValueError('Expected story catalog row.')
        key = row.get('ma'), row.get('mi')
        if any(type(value) is not int or not 0 <= value < (1 << 31) for value in key):
            raise ValueError('Invalid legacy story identifier.')
        keys[key] = None
    return tuple(keys)


def load_story_catalog(path):
    if not path:
        return ()
    try:
        return _compile_story_catalog(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        raise InputError('Invalid configured story catalog.') from None


KNOWN_STORY_PREREQUISITES = ((15, 6), (16, 6), (23, 6))
KNOWN_STORY_DISPLAY_ENTRIES = ((3, 12), (18, 8), (22, 5), (103, 1))
KNOWN_STORY_ENTRIES = (KNOWN_STORY_PREREQUISITES +
                       tuple((20, minor) for minor in range(1, 9)) +
                       KNOWN_STORY_DISPLAY_ENTRIES)
FRESH_STORY_EVENT_SENTINELS = {(100, 1), (24, 10)}
CLIENT_UNLOCK_TARGETS = {'101': 100, '107': 8, '110': 200000, '112': 999}

SAVE_ARRAY_FIELDS = {
    'scores_data': {'song_id': 'str', 'difficulty': 'int32',
                    'score': 'int32', 'time_played': 'int64'},
    'clearlamps_data': {'song_id': 'str', 'difficulty': 'int32', 'clear_type': 'int32'},
    'clearedsongs_data': {'song_id': 'str', 'difficulty': 'int32', 'grade': 'int32'},
    'unlocklist_data': {'unlock_key': 'str', 'complete': 'int32'},
    'story_data': {'ma': 'int32', 'mi': 'int32', 'c': 'bool', 'r': 'bool'},
}
SAVE_STRING_FIELDS = ('installid_data', 'devicemodelname_data', 'finalestate_data')
SCORE_OPTIONAL_FIELDS = {
    **{key: 'int32' for key in ('shiny_perfect_count', 'perfect_count', 'near_count',
                               'miss_count', 'health', 'modifier', 'best_clear_type',
                               'rank', 'version')},
}
SCORE_USER_OPTIONAL_FIELDS = {
    'rating': 'number', 'user_code': 'str',
    'is_skill_sealed': 'bool', 'is_char_uncapped': 'bool',
}


def _save_field_matches(value, kind):
    if kind == 'str':
        return isinstance(value, str)
    if kind == 'bool':
        return type(value) is bool
    if kind in ('int32', 'int64'):
        bits = 32 if kind == 'int32' else 64
        return type(value) is int and -(1 << (bits - 1)) <= value < (1 << (bits - 1))
    if kind == 'number':
        try:
            return type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            return False
    return False


class SaveData:

    def __init__(self, c=None) -> None:
        self.c = c
        self.user = None

        self.scores_data = []
        self.clearlamps_data = []
        self.clearedsongs_data = []
        self.unlocklist_data = []
        self.installid_data: str = ''
        self.devicemodelname_data: str = ''
        self.story_data = []
        self.createdAt: int = 0
        self.finalestate_data: str = ''
        self.version_data: int = 1

    def to_dict(self):
        scores = []
        for row in self.scores_data:
            if type(row.get('version')) is int and row['version'] == 1 and type(row.get('time_played')) is int:
                row = {**row, 'time_played': row['time_played'] * 1000}
            scores.append(row)
        return {
            'user_id': self.user.user_id,
            'story': {
                '': self.story_data
            },
            'devicemodelname': {
                'val': self.devicemodelname_data
            },
            'installid':  {
                'val': self.installid_data
            },
            'unlocklist': {
                '': self.unlocklist_data
            },
            'clearedsongs': {
                '': self.clearedsongs_data
            },
            'clearlamps': {
                '': self.clearlamps_data
            },
            'scores': {
                '': scores
            },
            'version': {
                'val': self.version_data
            },
            'createdAt': self.createdAt,
            'finalestate': {
                'val': self.finalestate_data
            }
        }

    def select_scores(self, user) -> None:
        '''
            parameter: `user` - instance of `User` or subclass
        '''
        self.user = user
        self.c.execute('''select scores_data, clearlamps_data from user_save where user_id=:a''',
                       {'a': user.user_id})
        x = self.c.fetchone()
        if not x:
            raise NoData(f'User `{user.user_id}` has no cloud save data')

        self.scores_data: list = json.loads(x[0])['']
        self.clearlamps_data: list = json.loads(x[1])['']

    def select_all(self, user) -> bool:
        '''
            parameter: `user` - instance of `User` or subclass
        '''
        self.user = user
        self.c.execute('''select * from user_save where user_id=:a''',
                       {'a': user.user_id})
        x = self.c.fetchone()
        has_save = x is not None
        if x:
            self.scores_data = json.loads(x[1])['']
            self.clearlamps_data = json.loads(x[2])['']
            self.clearedsongs_data = json.loads(x[3])['']
            self.unlocklist_data = json.loads(x[4])['']
            self.installid_data = json.loads(x[5])['val']
            self.devicemodelname_data = json.loads(x[6])['val']
            self.story_data = json.loads(x[7])['']
            if x[8] is not None:
                self.createdAt = int(x[8])
            self.finalestate_data = x[9] if x[9] is not None else ''

            version = UserKVTable(self.c, user.user_id, 'save')['version']
            self.version_data = int(version) if version is not None else 1

        if Config.SAVE_FULL_UNLOCK and self.version_data <= 1:
            catalog_path = Config.SAVE_UNLOCK_CATALOG_PATH
            if not catalog_path:
                sibling = Path(Config.SONGLIST_FILE_PATH).with_name('unlocks')
                catalog_path = str(sibling) if sibling.is_file() else ''
            catalog_targets = load_unlock_catalog(catalog_path)
            story_targets = load_story_catalog(Config.SAVE_STORY_CATALOG_PATH)
            self.installid_data = '0fcec8ed-7b62-48e2-9d61-55041a22b123'
            self.c.execute('select 1 from character where character_id=98')
            has_konzetsu_catalog = self.c.fetchone() is not None
            for i in self.story_data:
                i['c'] = True
                if not (has_konzetsu_catalog and (i.get('ma'), i.get('mi')) == (24, 10)):
                    i['r'] = True
            story_keys = {(i.get('ma'), i.get('mi')) for i in self.story_data}
            for major, minor in (*KNOWN_STORY_ENTRIES, *story_targets):
                if ((major, minor) not in story_keys
                        and (major, minor) not in FRESH_STORY_EVENT_SENTINELS):
                    self.story_data.append({'ma': major, 'mi': minor,
                                            'c': True, 'r': True})
                    story_keys.add((major, minor))
            unlocks = {i['unlock_key']: i for i in self.unlocklist_data}
            self.unlocklist_data = list(unlocks.values())
            for i in self.unlocklist_data:
                x = i['unlock_key']
                if is_challenge_state_key(x):
                    continue
                parts = x.split('|')
                if len(parts) == 4 and parts[2] == '109':
                    i['complete'] |= 3
                    continue
                if len(parts) == 3 and parts[2] in CLIENT_UNLOCK_TARGETS:
                    target = CLIENT_UNLOCK_TARGETS[parts[2]]
                elif x[:16] == 'aegleseeker|2|3|':
                    target = 10
                elif x == 'saikyostronger|2|3|einherjar|2':
                    target = 6
                elif x == 'saikyostronger|2|3|laqryma|2':
                    target = 3
                else:
                    target = 1
                i['complete'] = max(i['complete'], target)

            for key, target in catalog_targets:
                if key in unlocks:
                    unlocks[key]['complete'] = max(unlocks[key]['complete'], target)
                else:
                    row = {'unlock_key': key, 'complete': target}
                    unlocks[key] = row
                    self.unlocklist_data.append(row)

            for k in sorted(Constant.STICKER_UNLOCK_KEY):
                if k not in unlocks:
                    self.unlocklist_data.append({
                        'unlock_key': k,
                        'complete': 1
                    })

            for k in FINALE_SEAL_UNLOCK_KEYS:
                if k not in unlocks:
                    self.unlocklist_data.append({'unlock_key': k, 'complete': 100})

            self.finalestate_data = full_unlock_finale_state(self.finalestate_data)
            full_unlock_insight_chain(self.unlocklist_data)

        return has_save

    def select_upload_defaults(self, user) -> None:
        self.c.execute('select finalestate_data from user_save where user_id=?', (user.user_id,))
        row = self.c.fetchone()
        if row is not None:
            self.finalestate_data = row[0] if row[0] is not None else ''
            version = UserKVTable(self.c, user.user_id, 'save')['version']
            self.version_data = int(version) if version is not None else 1

    def update_all(self, user) -> None:
        if not self.c.connection.in_transaction:
            self.c.execute('begin')
        self.c.execute('savepoint cloud_save')
        try:
            self._update_all(user)
            UserKVTable(self.c, user.user_id, 'save')['version'] = self.version_data
        except Exception:
            self.c.execute('rollback to cloud_save')
            self.c.execute('release cloud_save')
            raise
        self.c.execute('release cloud_save')

    def _update_all(self, user) -> None:
        '''
            parameter: `user` - instance of `User` or subclass
        '''
        self.createdAt = int(time() * 1000)
        self.c.execute('''insert or replace into user_save values(:a,:b,:c,:d,:e,:f,:g,:h,:i,:j)''', {
            'a': user.user_id, 'b': json.dumps({'': self.scores_data}), 'c': json.dumps({'': self.clearlamps_data}), 'd': json.dumps({'': self.clearedsongs_data}), 'e': json.dumps({'': self.unlocklist_data}), 'f': json.dumps({'val': self.installid_data}), 'g': json.dumps({'val': self.devicemodelname_data}), 'h': json.dumps({'': self.story_data}), 'i': self.createdAt, 'j': self.finalestate_data})

    def set_value(self, key: str, value: str, checksum: str) -> None:
        '''
            Extract save data from the odd string given by the Arcaea client, and validate it
        '''
        if key not in (*SAVE_ARRAY_FIELDS, *SAVE_STRING_FIELDS, 'version_data'):
            raise KeyError(
                'Property `%s` is not found in the instance of `SaveData` class.' % key)
        if value is None and checksum is None:
            return
        if not isinstance(value, str) or not value or not isinstance(checksum, str):
            raise InputError('Missing cloud save data or checksum.')
        if md5(value) != checksum:
            raise InputError('Hash value of cloud save data mismatches.')

        def invalid_constant(_):
            raise ValueError('Non-finite JSON number.')

        def finite_float(text):
            result = float(text)
            if not math.isfinite(result):
                raise ValueError('Non-finite JSON number.')
            return result

        try:
            wrapper = json.loads(value, parse_constant=invalid_constant, parse_float=finite_float)
        except (ValueError, RecursionError):
            raise InputError('Invalid cloud save JSON.')
        wrapper_key = '' if key in SAVE_ARRAY_FIELDS else 'val'
        if not isinstance(wrapper, dict) or wrapper_key not in wrapper:
            raise InputError('Invalid cloud save wrapper.')
        parsed = wrapper[wrapper_key]
        if key in SAVE_STRING_FIELDS:
            if not isinstance(parsed, str):
                raise InputError('Invalid cloud save string.')
        elif key == 'version_data':
            if not _save_field_matches(parsed, 'int32'):
                raise InputError('Invalid cloud save version.')
            if parsed > 1:
                raise ArcError('Unsupported cloud save version.', error_code=9908)
        else:
            if not isinstance(parsed, list):
                raise InputError('Invalid cloud save array.')
            for row in parsed:
                if not isinstance(row, dict):
                    raise InputError('Invalid cloud save row.')
                fields = SAVE_ARRAY_FIELDS[key]
                if key == 'scores_data' and 'user_id' in row:
                    fields = {**fields, 'user_id': 'int32', 'name': 'str', 'character': 'int32'}
                for field, kind in fields.items():
                    if field not in row or not _save_field_matches(row[field], kind):
                        raise InputError('Invalid cloud save field: %s.' % field)
                optional = SCORE_OPTIONAL_FIELDS if key == 'scores_data' else (
                    {'ct': 'int32'} if key == 'clearlamps_data' else {})
                if key == 'scores_data' and 'user_id' in row:
                    optional = {**optional, **SCORE_USER_OPTIONAL_FIELDS}
                for field, kind in optional.items():
                    if field in row and not _save_field_matches(row[field], kind):
                        raise InputError('Invalid cloud save field: %s.' % field)
                if key == 'scores_data' and row.get('version') == 1 and not _save_field_matches(row['time_played'], 'int32'):
                    raise InputError('Invalid version-1 score timestamp.')
        self.__dict__[key] = parsed
