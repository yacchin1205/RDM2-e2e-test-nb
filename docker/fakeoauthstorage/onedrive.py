"""Microsoft identity platform OAuth 2.0 and Graph OneDrive endpoints used by RDM and WaterButler."""
import hashlib
import mimetypes
import os
import secrets
import tempfile
from urllib.parse import quote

from flask import Blueprint, abort, jsonify, request, send_file

from oauth import OAuthServer, lock, new_id, now

blueprint = Blueprint('onedrive', __name__)
DATA_DIR = tempfile.mkdtemp(prefix='onedrive-')
ACCOUNTS = {
    'onedrive-user-1': {'user_id': 'u00000001', 'drive_id': 'd00000001', 'name': 'OneDrive User 1',
                        'folder': 'e2e-folder-1'},
    'onedrive-user-2': {'user_id': 'u00000002', 'drive_id': 'd00000002', 'name': 'OneDrive User 2',
                        'folder': 'e2e-folder-2'},
}
CHILDREN_EXPANSIONS = {'children': lambda item: True, 'children($filter=folder ne null)': lambda item: item['folder']}

oauth = OAuthServer(blueprint, ACCOUNTS, '/common/oauth2/v2.0/authorize', '/common/oauth2/v2.0/token',
                    expires_in=3600, rotate_refresh_token=True)
items = {}
download_keys = {}
upload_sessions = {}


def create_item(account, name, parent, folder):
    item_id = new_id('i')
    timestamp = now()
    items[item_id] = {'id': item_id, 'account': account, 'name': name, 'parent': parent, 'folder': folder,
                      'created': timestamp, 'modified': timestamp, 'version': 1, 'versions': []}
    return items[item_id]


for _account, _info in ACCOUNTS.items():
    _info['root'] = create_item(_account, 'root', None, folder=True)['id']
    create_item(_account, _info['folder'], _info['root'], folder=True)


def children_of(item):
    return [child for child in items.values() if child['parent'] == item['id']]


def child_named(parent, name):
    for child in children_of(parent):
        if child['name'] == name:
            return child
    return None


def path_of(item):
    names = []
    while item['parent'] is not None:
        names.insert(0, quote(item['name']))
        item = items[item['parent']]
    return '/'.join(['/drive/root:'] + names)


def serialize(item, children=None):
    drive = {'driveId': ACCOUNTS[item['account']]['drive_id'], 'driveType': 'personal'}
    data = {'id': item['id'], 'name': item['name'], 'eTag': f'"{item["id"]},{item["version"]}"',
            'cTag': f'"c:{item["id"]},{item["version"]}"', 'createdDateTime': item['created'],
            'lastModifiedDateTime': item['modified'], 'webUrl': f'{request.host_url}view/{item["id"]}',
            'parentReference': dict(drive)}
    if item['parent'] is None:
        data['root'] = {}
    else:
        data['parentReference'].update(id=item['parent'], path=path_of(items[item['parent']]))
    if item['folder']:
        data.update(size=0, folder={'childCount': len(children_of(item))})
        if children is not None:
            data['children'] = [serialize(child) for child in children_of(item) if children(child)]
    else:
        version = item['versions'][-1]
        data.update(size=version['size'], file={'mimeType': mimetypes.guess_type(item['name'])[0]
                                                or 'application/octet-stream',
                                                'hashes': {'sha1Hash': version['sha1']}})
        data['@microsoft.graph.downloadUrl'] = f'{request.host_url}download/{version["download_key"]}'
    return data


def route(suffix, methods):
    """Register a view for an item addressed as root or by id, under /drive and /drives/<drive_id>."""
    def decorator(view):
        for drive in ('/v1.0/drive', '/v1.0/drives/<drive_id>'):
            for item in ('/root', '/items/<item_id>'):
                blueprint.add_url_rule(drive + item + suffix, view.__name__, view, methods=methods)
        return view
    return decorator


def resolve(account, drive_id, item_id):
    info = ACCOUNTS[account]
    if drive_id is not None and drive_id != info['drive_id']:
        abort(404)
    item = items.get(info['root'] if item_id == 'root' else item_id)
    if item is None or item['account'] != account:
        abort(404)
    return item


def remove(item):
    for child in children_of(item):
        remove(child)
    del items[item['id']]


def replace_existing(parent, name):
    existing = child_named(parent, name)
    if existing is not None:
        remove(existing)


def add_version(item, stored, size, sha1):
    key = secrets.token_urlsafe(24)
    download_keys[key] = stored
    item['versions'].append({'id': f'{len(item["versions"]) + 1}.0', 'stored': stored, 'size': size, 'sha1': sha1,
                             'modified': item['modified'], 'download_key': key})


def copy_item(source, parent, name):
    copy = create_item(source['account'], name, parent['id'], source['folder'])
    copy['versions'] = [dict(version) for version in source['versions']]
    for child in children_of(source):
        copy_item(child, copy, child['name'])
    return copy


def relocation_target(account, drive_id):
    body = request.get_json()
    if body['@microsoft.graph.conflictBehavior'] != 'replace':
        abort(400)
    return resolve(account, drive_id, body['parentReference']['id']), body['name']


@blueprint.get('/v1.0/me')
def me():
    account = oauth.account_of_request()
    info = ACCOUNTS[account]
    return jsonify(id=info['user_id'], displayName=info['name'], userPrincipalName=f'{account}@example.com')


@blueprint.get('/v1.0/users/<user_id>/drive')
def user_drive(user_id):
    info = ACCOUNTS[oauth.account_of_request()]
    if user_id != info['user_id']:
        abort(404)
    return jsonify(id=info['drive_id'], driveType='personal')


@route('', ['GET'])
def get_item(drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    expansions = [request.args[key] for key in ('$expand', 'expand') if key in request.args]
    if len(expansions) > 1 or any(expansion not in CHILDREN_EXPANSIONS for expansion in expansions):
        abort(400, f'Unsupported expansion: {expansions}')
    with lock:
        item = resolve(account, drive_id, item_id)
        return jsonify(serialize(item, CHILDREN_EXPANSIONS[expansions[0]] if expansions else None))


@route('', ['PATCH'])
def move_item(drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    with lock:
        item = resolve(account, drive_id, item_id)
        parent, name = relocation_target(account, drive_id)
        replace_existing(parent, name)
        item.update(parent=parent['id'], name=name, modified=now(), version=item['version'] + 1)
        return jsonify(serialize(item))


@route('', ['DELETE'])
def delete_item(drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    with lock:
        remove(resolve(account, drive_id, item_id))
    return '', 204


@route('/children', ['POST'])
def create_folder(drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    body = request.get_json()
    if body['folder'] != {}:
        abort(400)
    with lock:
        parent = resolve(account, drive_id, item_id)
        if child_named(parent, body['name']) is not None:
            return jsonify(error={'code': 'nameAlreadyExists', 'message': body['name']}), 409
        return jsonify(serialize(create_item(account, body['name'], parent['id'], folder=True))), 201


@route('/copy', ['POST'])
def copy(drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    with lock:
        source = resolve(account, drive_id, item_id)
        parent, name = relocation_target(account, drive_id)
        replace_existing(parent, name)
        copied = copy_item(source, parent, name)
    return '', 202, {'Location': f'{request.host_url}monitor/{copied["id"]}'}


@blueprint.get('/monitor/<item_id>')
def monitor(item_id):
    return jsonify(status='completed', resourceId=item_id)


@route('/versions', ['GET'])
def list_versions(drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    with lock:
        item = resolve(account, drive_id, item_id)
        return jsonify(value=[{'id': version['id'], 'lastModifiedDateTime': version['modified'],
                               'size': version['size']} for version in reversed(item['versions'])])


@route('/versions/<version_id>/content', ['GET'])
def version_content(version_id, drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    with lock:
        for version in resolve(account, drive_id, item_id)['versions']:
            if version['id'] == version_id:
                return send_file(version['stored'], conditional=True)
    abort(404)


@blueprint.get('/download/<key>')
def download(key):
    if key not in download_keys:
        abort(404)
    return send_file(download_keys[key], conditional=True)


def store_file(account, parent_id, name, stored, size, sha1):
    parent = items[parent_id]
    item = child_named(parent, name)
    if item is None:
        item, status = create_item(account, name, parent_id, folder=False), 201
    elif item['folder']:
        return jsonify(error={'code': 'nameAlreadyExists', 'message': name}), 409
    else:
        item.update(modified=now(), version=item['version'] + 1)
        status = 200
    add_version(item, stored, size, sha1)
    return jsonify(serialize(item)), status


@route(':/<name>:/content', ['PUT'])
def put_content(name, drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    if request.content_length:
        abort(400, 'Only empty files are uploaded with a single request')
    stored = os.path.join(DATA_DIR, new_id('v'))
    open(stored, 'wb').close()
    with lock:
        parent = resolve(account, drive_id, item_id)
        return store_file(account, parent['id'], name, stored, 0, hashlib.sha1().hexdigest().upper())


@route(':/<name>:/createUploadSession', ['POST'])
def create_upload_session(name, drive_id=None, item_id='root'):
    account = oauth.account_of_request()
    with lock:
        parent = resolve(account, drive_id, item_id)
    token = secrets.token_urlsafe(24)
    upload_sessions[token] = {'account': account, 'parent': parent['id'], 'name': name, 'received': 0,
                              'stored': os.path.join(DATA_DIR, new_id('v')), 'sha1': hashlib.sha1()}
    return jsonify(uploadUrl=f'{request.host_url}upload-session/{token}', expirationDateTime=now())


@blueprint.put('/upload-session/<token>')
def upload_fragment(token):
    session = upload_sessions.get(token)
    if session is None:
        abort(404)
    unit, _, spec = request.headers['Content-Range'].partition(' ')
    span, _, total = spec.partition('/')
    start, end = (int(value) for value in span.split('-'))
    if unit != 'bytes' or start != session['received']:
        abort(400, f'Unexpected range {request.headers["Content-Range"]}, received {session["received"]}')
    with open(session['stored'], 'ab') as stream:
        while chunk := request.stream.read(1024 * 1024):
            session['sha1'].update(chunk)
            session['received'] += len(chunk)
            stream.write(chunk)
    if session['received'] != end + 1:
        abort(400, f'Expected bytes up to {end}, received {session["received"]}')
    if session['received'] < int(total):
        return jsonify(expirationDateTime=now(), nextExpectedRanges=[f'{session["received"]}-']), 202
    del upload_sessions[token]
    with lock:
        return store_file(session['account'], session['parent'], session['name'], session['stored'],
                          session['received'], session['sha1'].hexdigest().upper())
