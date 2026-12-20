from functools import wraps
from traceback import format_exc

from flask import current_app, g, jsonify

from core.bundle import BundleParser
from core.config_manager import Config
from core.error import ArcError, LowVersion, NoAccess

has_arc_hash = False
try:
    from core.arc_crypto import ArcHashChecker  # type: ignore
    has_arc_hash = True
except ModuleNotFoundError:
    pass

default_error = ArcError('Unknown Error', status=500)


def error_return(e: ArcError = default_error):  # error return
    # -7 Error occurred while processing the transaction
    # -5 All songs have already been downloaded
    # -4 Your account has been logged in elsewhere
    # -3 Cannot connect to server
    # 2 Arcaea server is under maintenance
    # 5 Please update Arcaea to the latest version
    # 9 New version, please wait a few minutes
    # 11 Game content needs updating, returning to main screen
    # 100 Cannot log in from this IP address
    # 101 Username taken
    # 102 Email already registered
    # 103 An account has already been created on this device
    # 104 Wrong username or password
    # 105 Logged in from two devices within 24 hours
    # 106 121 Account frozen
    # 107 Not enough stamina
    # 113 Event has ended
    # 114 Event has ended, your score will not be submitted
    # 115 Please enter a valid email address
    # 120 Account ban warning
    # 122 Account temporarily frozen
    # 123 Account restricted
    # 124 You cannot create a new account from this IP address today
    # 150 Sorry, this feature is restricted for you
    # 151 This feature is currently unavailable
    # 160 Account email not verified, please check your inbox
    # 161 Account verification expired, please register again
    # 401 User does not exist
    # 403 Cannot connect to server
    # 501 502 -6 This item is currently unavailable
    # 504 Invalid serial code
    # 505 This serial code has already been used
    # 506 You already own this item
    # 601 Friend list is full
    # 602 This user is already a friend
    # 604 You cannot add yourself as a friend
    # 903 Download limit exceeded, retry after 24 hours
    # 905 Please wait 24 hours before using this feature again
    # 910 Must wait x minutes before re-requesting the verification email, extra: retry_at
    # 1001 Device limit reached
    # 1002 This device has already used this feature
    # 1201 Room is full
    # 1202 Invalid room code
    # 1203 Please update Arcaea to the latest version
    # 1205 This room cannot be joined right now
    # 9801 Problem downloading the song, please try again
    # 9802 Problem saving the song, check device storage
    # 9803 Download cancelled
    # 9905 No data found in the cloud
    # 9907 Problem updating data
    # 9908 Server only supports the latest version, please update Arcaea
    # Other: unknown error
    r = {'success': False, 'error_code': e.error_code}
    if e.extra_data:
        r['extra'] = e.extra_data

    return jsonify(r), e.status


def success_return(value=None):
    r = {'success': True}
    if value is not None:
        r['value'] = value
    return jsonify(r)


def arc_try(view):
    '''Replaces try/except, logs `ArcError` as warning'''
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        try:
            data = view(*args, **kwargs)
            if data is None:
                return error_return()
            return data
        except ArcError as e:
            if Config.ALLOW_WARNING_LOG:
                current_app.logger.warning(format_exc())
            user = g.get('user', None)
            current_app.logger.warning(
                f'{user.user_id if user is not None else ''} - {e.error_code}|{e.api_error_code}: {e}')
            return error_return(e)

    return wrapped_view


def header_check(request) -> ArcError:
    '''Check whether request headers are valid'''
    headers = request.headers
    if Config.ALLOW_APPVERSION:  # version check
        if 'AppVersion' not in headers or headers['AppVersion'] not in Config.ALLOW_APPVERSION:
            return LowVersion('Invalid app version', 5)
    if request.method == 'GET' and 'ContentBundle' in headers and headers['ContentBundle'] != BundleParser.max_bundle_version.get(headers.get('AppVersion', ''), '0.0.0'):
        return LowVersion('Invalid content bundle version', 11)

    if has_arc_hash and not ArcHashChecker(request).check():
        return NoAccess('Invalid request')

    return None
