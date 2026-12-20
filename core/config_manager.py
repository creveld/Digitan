import secrets


class Config:
    '''
    Default config

    Note (architecture): Config is a global singleton whose values are fixed at module-import time.
    Therefore user config (config.py / ARCAEA_JSON_CONFIG_PATH) must be loaded
    before other modules are imported (see _load_user_config in main.py).
    Tests bypass via patch.object(Config, ...). Full separation needs dependency-injection refactor,
    but regression risk is high, so keep as-is.
    '''

    HOST = '0.0.0.0'
    PORT = 8000

    DEPLOY_MODE = 'waitress'
    USE_PROXY_FIX = True
    USE_CORS = False

    SONG_FILE_HASH_PRE_CALCULATE = True

    GAME_API_PREFIX = ['/digitan/42', '/overload/41', '/']  # str | list[str]
    OLD_GAME_API_PREFIX = []  # str | list[str]

    ALLOW_APPVERSION = []  # list[str]

    BUNDLE_STRICT_MODE = False

    SET_LINKPLAY_SERVER_AS_SUB_PROCESS = True

    LINKPLAY_HOST = '0.0.0.0'
    LINKPLAY_UDP_PORT = 8001
    LINKPLAY_TCP_PORT = 8002
    LINKPLAY_AUTHENTICATION = 'rlarhsid'
    LINKPLAY_DISPLAY_HOST = ''
    LINKPLAY_TCP_SECRET_KEY = '1145141919810'

    SSL_CERT = ''
    SSL_KEY = ''

    IS_APRILFOOLS = False

    ENABLE_WORLD_RANK = False
    WORLD_RANK_MAX = 200

    AVAILABLE_MAP = []  # list[str]

    USERNAME = 'rlarhsid'
    PASSWORD = 'admin'

    SECRET_KEY = secrets.token_hex(32)  # random per-process when unset (hardcoded default removed)

    API_TOKEN = '1210'

    DOWNLOAD_LINK_PREFIX = ''  # http(s)://host(:port)/download/
    BUNDLE_DOWNLOAD_LINK_PREFIX = ''  # http(s)://host(:port)/bundle_download/

    DOWNLOAD_USE_NGINX_X_ACCEL_REDIRECT = False
    NGINX_X_ACCEL_REDIRECT_PREFIX = '/nginx_download/'
    BUNDLE_NGINX_X_ACCEL_REDIRECT_PREFIX = '/nginx_bundle_download/'
    REMOTE_DOWNLOAD_MODE = 'localhost'
    REMOTE_DOWNLOAD_OPTIONS = {
        'nginx': {
            # nginx secure_link
            'download_link_host': 'http://please.change.this.to.your.domain:port',
            'download_link_prefix': '/arcaea_server_download',
            'bundle_download_link_host': 'http://please.change.this.to.your.domain:port',
            'bundle_download_link_prefix': '/arcaea_server_bundle_download',
            'secret_key': 'nginx_secure_link_md5_secret_key',
        },
        's3': {
            'endpoint_url': 'https://s3.your-cloud.com',
            'aws_access_key_id': 'your_aws_access_key_id',
            'aws_secret_access_key': 'your_aws_secret_access_key',
            'config': {
                'signature_version': 's3v4',
                's3': {
                    'addressing_style': 'path'
                }
            },
            'region_name': 'us-east-1',
            'song_bucket_name': 'your_bucket_name',
            'bundle_bucket_name': 'your_bundle_bucket_name_which_can_be_same_as_bucket_name',
            'song_file_key_prefix': 'songs/',
            'bundle_file_key_prefix': 'bundles/',
        }
    }

    DOWNLOAD_TIMES_LIMIT = 3000
    DOWNLOAD_TIME_GAP_LIMIT = 1000

    DOWNLOAD_FORBID_WHEN_NO_ITEM = True

    BUNDLE_DOWNLOAD_TIMES_LIMIT = '1000/60 minutes'
    BUNDLE_DOWNLOAD_TIME_GAP_LIMIT = 3000

    LOGIN_DEVICE_NUMBER_LIMIT = 3
    ALLOW_LOGIN_SAME_DEVICE = True
    ALLOW_BAN_MULTIDEVICE_USER_AUTO = False

    ALLOW_SCORE_WITH_NO_SONG = False

    ALLOW_INFO_LOG = False
    ALLOW_WARNING_LOG = False

    DEFAULT_MEMORIES = 0

    UPDATE_WITH_NEW_CHARACTER_DATA = True

    CHARACTER_FULL_UNLOCK = False
    WORLD_SONG_FULL_UNLOCK = False
    WORLD_SONG_FULL_UNLOCK_WITHOUT_MAP = True
    WORLD_SCENERY_FULL_UNLOCK = False
    ONLINE_BANNER_FULL_UNLOCK = True

    SAVE_FULL_UNLOCK = False

    # Fork port: unlock/story catalog path applied on cloud-save full unlock
    SAVE_UNLOCK_CATALOG_PATH = ''
    SAVE_STORY_CATALOG_PATH = './database/init/story.json'

    ALLOW_SELF_ACCOUNT_DELETE = False

    DEPLOY_OPTIONS = {
        'gunicorn': {
            'bind': f'{HOST}:{PORT}',
            'worker_class': 'sync',
            'workers': 1,
            'threads': 4,
            'timeout': 30,
            'certfile': SSL_CERT or None,
            'keyfile': SSL_KEY or None,
        },
    }

    # ------------------------------------------

    # You can change this to make another PTT mechanism.
    # BEST30_WEIGHT = 1 / 40
    # RECENT10_WEIGHT = 1 / 40
    # BEST10_WEIGHT = 0
    # BEST50_WEIGHT = 0
    # CLEAR_BONUS = 0.0
    BEST30_WEIGHT = 0
    RECENT10_WEIGHT = 0
    BEST10_WEIGHT = 1 / 60
    BEST50_WEIGHT = 1 / 60
    CLEAR_BONUS = 0.2

    INVASION_START_WEIGHT = 0.1
    INVASION_HARD_WEIGHT = 0.1

    MAX_FRIEND_COUNT = 50

    WORLD_MAP_FOLDER_PATH = './database/map/'
    # Fork port: lephon-nell map phase data folder
    WORLD_MAP_LEPHON_NELL_FOLDER_PATH = './database/map_lephon_nell'
    SONG_FILE_FOLDER_PATH = './database/songs/'
    SONGLIST_FILE_PATH = './database/songs/songlist'
    CONTENT_BUNDLE_FOLDER_PATH = './database/bundle/'
    SQLITE_DATABASE_PATH = './database/arcaea_database.db'
    SQLITE_DATABASE_BACKUP_FOLDER_PATH = './database/backup/'
    DATABASE_INIT_PATH = './database/init/'
    SQLITE_LOG_DATABASE_PATH = './database/arcaea_log.db'
    SQLITE_DATABASE_DELETED_PATH = './database/arcaea_database_deleted.db'
    LOG_FOLDER_PATH = './log/'

    GAME_LOGIN_RATE_LIMIT = '30/5 minutes'
    API_LOGIN_RATE_LIMIT = '10/5 minutes'
    GAME_REGISTER_IP_RATE_LIMIT = '10/1 day'
    GAME_REGISTER_DEVICE_RATE_LIMIT = '3/1 day'
    SCORE_UPLOAD_RATE_LIMIT = '60/1 minutes'   # score upload rate limit
    WORLD_MAP_RATE_LIMIT = '120/1 minutes'     # world map entry rate limit

    NOTIFICATION_EXPIRE_TIME = 3 * 60 * 1000


class ConfigManager:

    @staticmethod
    def load(config) -> None:
        ConfigManager.load_dict(config.__dict__)

    @staticmethod
    def load_dict(config) -> None:
        for k, v in config.items():
            if k.startswith('__') or k.endswith('__'):
                continue
            if hasattr(Config, k):
                setattr(Config, k, v)
