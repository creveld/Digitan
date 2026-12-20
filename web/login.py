import functools
import hashlib
import hmac
import time

from core.config_manager import Config
from flask import (Blueprint, flash, g, redirect, render_template, request,
                   session, url_for)

bp = Blueprint('login', __name__, url_prefix='/web')

SESSION_TTL = 1800  # Admin session TTL (seconds)


@bp.route('/login', methods=('GET', 'POST'))
def login():
    # Login
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        error = None

        if not hmac.compare_digest(username, Config.USERNAME) or not hmac.compare_digest(password, Config.PASSWORD):
            error = 'Incorrect username or password.'

        if error is None:
            session.clear()
            hash_session = username + \
                hashlib.sha256(password.encode('utf8')).hexdigest()
            hash_session = hashlib.sha256(
                hash_session.encode('utf8')).hexdigest()
            session['user_id'] = hash_session
            session['login_ts'] = int(time.time())
            return redirect(url_for('index.index'))

        flash(error)

    return render_template('web/login.html')


@bp.route('/logout')
def logout():
    # Logout
    session.clear()
    flash('Successfully log out.')
    return redirect(url_for('index.index'))


def login_required(view):
    # Login check, written as a decorator
    @functools.wraps(view)
    def wrapped_view(**kwargs):
        x = session.get('user_id')
        login_ts = session.get('login_ts')

        hash_session = Config.USERNAME + \
            hashlib.sha256(Config.PASSWORD.encode('utf8')).hexdigest()
        hash_session = hashlib.sha256(hash_session.encode('utf8')).hexdigest()

        # Constant-time compare + session expiry check
        if x is None or login_ts is None or time.time() - login_ts > SESSION_TTL \
                or not hmac.compare_digest(x, hash_session):
            session.clear()
            return redirect(url_for('login.login'))

        g.user = {'user_id': x, 'username': Config.USERNAME}
        return view(**kwargs)

    return wrapped_view
