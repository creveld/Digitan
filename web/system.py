import hashlib
import time
from random import Random

from core.sql import Connect


def int2b(x):
    # Convert between int and bool
    if x is None or x == 0:
        return False
    else:
        return True


def random_str(randomlength=10):
    # Generate random string
    s = ''
    chars = 'AaBbCcDdEeFfGgHhIiJjKkLlMmNnOoPpQqRrSsTtUuVvWwXxYyZz0123456789'
    length = len(chars) - 1
    random = Random()
    for _ in range(randomlength):
        s += chars[random.randint(0, length)]
    return s


def update_user_char(c):
    # Update user_char_full with character data
    c.execute('''select character_id, max_level, is_uncapped from character''')
    x = c.fetchall()
    c.execute('''select user_id from user''')
    y = c.fetchall()
    if x and y:
        for j in y:
            for i in x:
                c.execute('''delete from user_char_full where user_id=:a and character_id=:b''', {
                          'a': j[0], 'b': i[0]})
                exp = 25000 if i[1] == 30 else 10000
                c.execute('''insert into user_char_full values(?,?,?,?,?,?,?)''',
                          (j[0], i[0], i[1], exp, i[2], 0))


def get_all_item():
    # Query all item data
    with Connect() as c:
        c.execute('''select * from item''')
        x = c.fetchall()
        re = []
        if x:
            for i in x:
                re.append({'item_id': i[0],
                           'type': i[1],
                           'is_available': int2b(i[2])
                           })

    return re


def get_all_purchase():
    # Query all purchase data
    with Connect() as c:
        c.execute('''select * from purchase''')
        x = c.fetchall()
        re = []
        if x:
            for i in x:

                discount_from = None
                discount_to = None
                discount_reason = 'Yes' if i[5] == 'anni5tix' else 'No'

                if i[3] and i[3] >= 0:
                    discount_from = time.strftime(
                        '%Y-%m-%d %H:%M:%S', time.localtime(int(i[3])/1000))
                if i[4] and i[4] >= 0:
                    discount_to = time.strftime(
                        '%Y-%m-%d %H:%M:%S', time.localtime(int(i[4])//1000))

                c.execute(
                    '''select * from purchase_item where purchase_name=?''', (i[0],))
                y = c.fetchall()
                items = []
                if y:
                    for j in y:
                        items.append(
                            {'item_id': j[1], 'type': j[2], 'amount': j[3]})

                re.append({'purchase_name': i[0],
                           'price': i[1],
                           'orig_price': i[2],
                           'discount_from': discount_from,
                           'discount_to': discount_to,
                           'discount_reason': discount_reason,
                           'items': items
                           })

    return re


def add_one_present(present_id, expire_ts, description, item_id, item_type, item_amount):
    # Add a present

    message = None
    with Connect() as c:
        c.execute(
            '''select exists(select * from present where present_id=:a)''', {'a': present_id})
        if c.fetchone() == (0,):
            c.execute(
                '''select exists(select * from item where item_id=? and type=?)''', (item_id, item_type))
            if c.fetchone() == (1,):
                c.execute('''insert into present values(:a,:b,:c)''', {
                    'a': present_id, 'b': expire_ts, 'c': description})
                c.execute('''insert into present_item values(?,?,?,?)''',
                          (present_id, item_id, item_type, item_amount))
                message = 'Successfully add it.'
            else:
                message = 'The item does not exist.'
        else:
            message = 'The present exists.'

    return message


def delete_one_present(present_id):
    # Delete a present

    message = None
    with Connect() as c:
        c.execute(
            '''select exists(select * from present where present_id=:a)''', {'a': present_id})
        if c.fetchone() == (1,):
            c.execute('''delete from present where present_id = :a''',
                      {'a': present_id})
            c.execute('''delete from user_present where present_id =:a''', {
                'a': present_id})
            c.execute('''delete from present_item where present_id =:a''', {
                'a': present_id})
            message = 'Successfully delete it.'
        else:
            message = 'The present does not exist.'

    return message


def is_present_available(c, present_id):
    # Check if present_id is valid
    c.execute(
        '''select exists(select * from present where present_id = :a)''', {'a': present_id})

    if c.fetchone() == (1,):
        return True
    else:
        return False


def deliver_one_user_present(c, present_id, user_id):
    # Add a present to a player; duplicates are silent
    c.execute('''select exists(select * from user_present where user_id=:a and present_id=:b)''',
              {'a': user_id, 'b': present_id})
    if c.fetchone() == (0,):
        c.execute('''insert into user_present values(:a,:b)''',
                  {'a': user_id, 'b': present_id})
    return


def deliver_all_user_present(c, present_id):
    # Add a present to all players
    c.execute('''select user_id from user''')
    x = c.fetchall()
    if x:
        c.execute('''delete from user_present where present_id=:b''',
                  {'b': present_id})
        for i in x:
            c.execute('''insert into user_present values(:a,:b)''',
                      {'a': i[0], 'b': present_id})

    return


def add_one_redeem(code, redeem_type, item_id, item_type, item_amount):
    # Add a redeem code

    message = None
    with Connect() as c:
        c.execute(
            '''select exists(select * from redeem where code=:a)''', {'a': code})
        if c.fetchone() == (0,):
            c.execute(
                '''select exists(select * from item where item_id=? and type=?)''', (item_id, item_type))
            if c.fetchone() == (1,):
                c.execute('''insert into redeem values(:a,:c)''', {
                    'a': code, 'c': redeem_type})
                c.execute('''insert into redeem_item values(?,?,?,?)''',
                          (code, item_id, item_type, item_amount))
                message = 'Successfully add it.'
            else:
                message = 'The item does not exist.'
        else:
            message = 'The redeem code exists.'

    return message


def add_some_random_redeem(amount, redeem_type, item_id, item_type, item_amount):
    # Generate a batch of 10-char redeem codes

    message = None
    with Connect() as c:
        c.execute(
            '''select exists(select * from item where item_id=? and type=?)''', (item_id, item_type))
        if c.fetchone() == (0,):
            return 'The item does not exist.'
        i = 1
        while i <= amount:
            code = random_str()
            c.execute(
                '''select exists(select * from redeem where code=:a)''', {'a': code})
            if c.fetchone() == (0,):
                c.execute('''insert into redeem values(:a,:c)''',
                          {'a': code, 'c': redeem_type})
                c.execute('''insert into redeem_item values(?,?,?,?)''',
                          (code, item_id, item_type, item_amount))
                i += 1

        message = 'Successfully add it.'

    return message


def delete_one_redeem(code):
    # Delete a redeem code

    message = None
    with Connect() as c:
        c.execute(
            '''select exists(select * from redeem where code=:a)''', {'a': code})
        if c.fetchone() == (1,):
            c.execute('''delete from redeem where code = :a''', {'a': code})
            c.execute(
                '''delete from user_redeem where code =:a''', {'a': code})
            c.execute(
                '''delete from redeem_item where code =:a''', {'a': code})
            message = 'Successfully delete it.'
        else:
            message = 'The redeem code does not exist.'

    return message


def change_userpwd(c, user_id, password):
    # Change user password
    hash_pwd = hashlib.sha256(password.encode('utf8')).hexdigest()
    c.execute('''update user set password =:a where user_id=:b''',
              {'a': hash_pwd, 'b': user_id})
    return


def ban_one_user(c, user_id):
    # Ban user
    c.execute('''update user set password = '' where user_id=:a''',
              {'a': user_id})
    c.execute('''delete from login where user_id=:a''', {'a': user_id})
    return
