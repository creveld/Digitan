from flask import Blueprint, request

from core.config_manager import Config
from core.error import MapLocked, RateLimit
from core.limiter import ArcLimiter
from core.sql import Connect
from core.user import UserOnline
from core.world import MapParser, UserMap

from .auth import auth_required
from .func import arc_try, success_return

bp = Blueprint('world', __name__, url_prefix='/world')

world_map_limiter = ArcLimiter(Config.WORLD_MAP_RATE_LIMIT, 'world_map')


@bp.route('/map/me', methods=['GET'])  # get world mode info, all maps
@auth_required(request)
@arc_try
def world_all(user_id):
    with Connect() as c:
        user = UserOnline(c, user_id)
        user.select_user_about_current_map()
        user.select_user()

        maps = []
        for x in MapParser.get_world_all(c, user):
            if x.map_id == 'lephon_nell' and user.lephon_nell_state == 4:
                continue
            maps.append(x.to_dict(has_map_info=True, has_rewards=True))

        return success_return({
            'current_map': user.current_map.map_id,
            'user_id': user_id,
            'maps': maps
        })


@bp.route('/map/me', methods=['POST'])  # enter map
@auth_required(request)
@arc_try
def world_in(user_id):
    if not world_map_limiter.hit(str(user_id)):
        raise RateLimit('Too many world map requests.', 123, -203)
    with Connect(begin_mode='IMMEDIATE') as c:
        arcmap = UserMap(c, request.form['map_id'], UserOnline(c, user_id))
        if arcmap.unlock():
            return success_return(arcmap.to_dict())
        raise MapLocked('The map requirements are not met.')


@bp.route('/map/me/<map_id>', methods=['GET'])  # get full info for one map
@auth_required(request)
@arc_try
def world_one(user_id, map_id):
    with Connect() as c:
        arcmap = UserMap(c, map_id, UserOnline(c, user_id))
        arcmap.change_user_current_map()
        return success_return({
            'user_id': user_id,
            'current_map': map_id,
            'maps': [arcmap.to_dict(has_map_info=True, has_steps=True)]
        })
