"""Google OAuth 2.0 and Drive v2 endpoints used by RDM and WaterButler."""
import hashlib
import mimetypes
import os
import re
import secrets
import tempfile
from urllib.parse import urlencode

from flask import Blueprint, abort, jsonify, request, send_file

from oauth import OAuthServer, lock, new_id, now

blueprint = Blueprint('googledrive', __name__)
DATA_DIR = tempfile.mkdtemp(prefix='googledrive-')
FOLDER_MIME_TYPE = 'application/vnd.google-apps.folder'
ACCOUNTS = {
    'googledrive-user-1': {'sub': '100000000000000000001', 'name': 'Drive User 1', 'folder': 'e2e-folder-1'},
    'googledrive-user-2': {'sub': '100000000000000000002', 'name': 'Drive User 2', 'folder': 'e2e-folder-2'},
}

oauth = OAuthServer(blueprint, ACCOUNTS, '/o/oauth2/auth', '/oauth2/v3/token', expires_in=3599,
                    rotate_refresh_token=False)
uploads = {}
files = {}


def create_item(account, title, mime_type, parent_id):
    item_id = new_id('f')
    timestamp = now()
    files[item_id] = {
        'id': item_id, 'account': account, 'title': title, 'mimeType': mime_type,
        'parents': [parent_id] if parent_id else [], 'trashed': False,
        'createdDate': timestamp, 'modifiedDate': timestamp, 'version': 1, 'revisions': [],
    }
    return files[item_id]


for _account, _info in ACCOUNTS.items():
    _info['root'] = create_item(_account, 'My Drive', FOLDER_MIME_TYPE, None)['id']
    create_item(_account, _info['folder'], FOLDER_MIME_TYPE, _info['root'])


def owned_item(account, item_id):
    item = files.get(item_id)
    if item is None or item['account'] != account:
        abort(404)
    return item


def serialize_revision(item, revision):
    return {
        'kind': 'drive#revision', 'id': revision['id'], 'etag': f'"{revision["id"]}"',
        'mimeType': item['mimeType'], 'modifiedDate': revision['modifiedDate'],
        'originalFilename': revision['originalFilename'], 'md5Checksum': revision['md5Checksum'],
        'fileSize': str(revision['size']),
        'downloadUrl': f'{request.host_url}download/{item["id"]}/{revision["id"]}',
    }


def serialize_item(item):
    root = ACCOUNTS[item['account']]['root']
    data = {
        'kind': 'drive#file', 'id': item['id'], 'title': item['title'], 'mimeType': item['mimeType'],
        'parents': [{'kind': 'drive#parentReference', 'id': parent, 'isRoot': parent == root}
                    for parent in item['parents']],
        'labels': {'trashed': item['trashed']},
        'createdDate': item['createdDate'], 'modifiedDate': item['modifiedDate'],
        'version': str(item['version']), 'etag': f'"{item["id"]}-{item["version"]}"',
        'userPermission': {'kind': 'drive#permission', 'id': 'me', 'type': 'user', 'role': 'owner'},
        'alternateLink': f'{request.host_url}file/{item["id"]}',
    }
    if item['mimeType'] != FOLDER_MIME_TYPE:
        latest = serialize_revision(item, item['revisions'][-1])
        data.update({key: latest[key] for key in ('fileSize', 'md5Checksum', 'downloadUrl', 'originalFilename')})
    return data


CLAUSE = re.compile(
    r"\s*(?:'(?P<parent>(?:[^'\\]|\\.)*)' in parents"
    r"|trashed = (?P<trashed>true|false)"
    r"|(?P<field>title|mimeType) (?P<op>=|!=) '(?P<value>(?:[^'\\]|\\.)*)')\s*(?:and\b|$)"
)


def unescape(value):
    return re.sub(r'\\(.)', r'\1', value)


def parse_query(query):
    """Parse the subset of the Drive v2 search syntax that RDM and WaterButler send."""
    conditions = []
    position = 0
    while position < len(query):
        match = CLAUSE.match(query, position)
        if match is None:
            abort(400, f'Unsupported query: {query[position:]}')
        if match['parent'] is not None:
            parent = unescape(match['parent'])
            conditions.append(lambda item, parent=parent: parent in item['parents'])
        elif match['trashed'] is not None:
            trashed = match['trashed'] == 'true'
            conditions.append(lambda item, trashed=trashed: item['trashed'] == trashed)
        else:
            field, value, equal = match['field'], unescape(match['value']), match['op'] == '='
            conditions.append(lambda item, field=field, value=value, equal=equal: (item[field] == value) == equal)
        position = match.end()
    return conditions


def search(account, query, parent=None):
    conditions = parse_query(query)
    if parent is not None:
        conditions.append(lambda item: parent in item['parents'])
    return [item for item in files.values()
            if item['account'] == account and all(condition(item) for condition in conditions)]


@blueprint.get('/oauth2/v3/userinfo')
def userinfo():
    account = oauth.account_of_token(request.args['access_token'])
    return jsonify(sub=ACCOUNTS[account]['sub'], name=ACCOUNTS[account]['name'])


@blueprint.get('/drive/v2/about')
def about():
    account = oauth.account_of_request()
    return jsonify(kind='drive#about', name=ACCOUNTS[account]['name'], rootFolderId=ACCOUNTS[account]['root'])


@blueprint.get('/drive/v2/files')
def list_files():
    account = oauth.account_of_request()
    with lock:
        items = [serialize_item(item) for item in search(account, request.args.get('q', ''))]
    return jsonify(kind='drive#fileList', items=items)


@blueprint.get('/drive/v2/files/<item_id>/children')
def list_children(item_id):
    account = oauth.account_of_request()
    with lock:
        owned_item(account, item_id)
        items = search(account, request.args.get('q', ''), parent=item_id)
        return jsonify(kind='drive#childList', items=[{'kind': 'drive#childReference', 'id': item['id']} for item in items])


@blueprint.get('/drive/v2/files/<item_id>')
def get_file(item_id):
    account = oauth.account_of_request()
    with lock:
        return jsonify(serialize_item(owned_item(account, item_id)))


@blueprint.post('/drive/v2/files')
def create_folder():
    account = oauth.account_of_request()
    body = request.get_json()
    if body['mimeType'] != FOLDER_MIME_TYPE or len(body['parents']) != 1:
        abort(400)
    with lock:
        parent = owned_item(account, body['parents'][0]['id'])
        return jsonify(serialize_item(create_item(account, body['title'], FOLDER_MIME_TYPE, parent['id'])))


@blueprint.patch('/drive/v2/files/<item_id>')
def move_file(item_id):
    account = oauth.account_of_request()
    body = request.get_json()
    if set(body) - {'parents', 'title'}:
        abort(400)
    with lock:
        item = owned_item(account, item_id)
        if 'parents' in body:
            item['parents'] = [owned_item(account, parent['id'])['id'] for parent in body['parents']]
        if 'title' in body:
            item['title'] = body['title']
        item['modifiedDate'] = now()
        item['version'] += 1
        return jsonify(serialize_item(item))


@blueprint.put('/drive/v2/files/<item_id>')
def trash_file(item_id):
    account = oauth.account_of_request()
    body = request.get_json()
    if body != {'labels': {'trashed': 'true'}}:
        abort(400)
    with lock:
        item = owned_item(account, item_id)
        item['trashed'] = True
        item['version'] += 1
        return jsonify(serialize_item(item))


@blueprint.post('/drive/v2/files/<item_id>/copy')
def copy_file(item_id):
    account = oauth.account_of_request()
    body = request.get_json()
    with lock:
        source = owned_item(account, item_id)
        if source['mimeType'] == FOLDER_MIME_TYPE or len(body['parents']) != 1:
            abort(400)
        parent = owned_item(account, body['parents'][0]['id'])
        copy = create_item(account, body['title'], source['mimeType'], parent['id'])
        copy['revisions'].append(dict(source['revisions'][-1], id=new_id('r'), modifiedDate=copy['modifiedDate'],
                                      originalFilename=body['title']))
        return jsonify(serialize_item(copy))


@blueprint.get('/drive/v2/files/<item_id>/revisions')
def list_revisions(item_id):
    account = oauth.account_of_request()
    with lock:
        item = owned_item(account, item_id)
        return jsonify(kind='drive#revisionList', items=[serialize_revision(item, r) for r in item['revisions']])


def find_revision(item, revision_id):
    for revision in item['revisions']:
        if revision['id'] == revision_id:
            return revision
    abort(404)


@blueprint.get('/drive/v2/files/<item_id>/revisions/<revision_id>')
def get_revision(item_id, revision_id):
    account = oauth.account_of_request()
    with lock:
        item = owned_item(account, item_id)
        return jsonify(serialize_revision(item, find_revision(item, revision_id)))


@blueprint.get('/download/<item_id>/<revision_id>')
def download(item_id, revision_id):
    account = oauth.account_of_request()
    with lock:
        item = owned_item(account, item_id)
        revision = find_revision(item, revision_id)
    return send_file(revision['path'], mimetype=item['mimeType'], conditional=True)


@blueprint.route('/upload/drive/v2/files', methods=['POST', 'PUT'], defaults={'item_id': None})
@blueprint.route('/upload/drive/v2/files/<item_id>', methods=['POST', 'PUT'])
def upload(item_id):
    account = oauth.account_of_request()
    if request.args['uploadType'] != 'resumable':
        abort(400)
    upload_id = request.args.get('upload_id')
    if upload_id is None:
        return start_upload(account, item_id)
    return finish_upload(account, item_id, upload_id)


def start_upload(account, item_id):
    metadata = request.get_json()
    if len(metadata['parents']) != 1:
        abort(400)
    with lock:
        owned_item(account, metadata['parents'][0]['id'])
        if item_id is not None:
            owned_item(account, item_id)
        upload_id = secrets.token_urlsafe(24)
        uploads[upload_id] = {'account': account, 'item_id': item_id, 'metadata': metadata,
                              'size': int(request.headers['X-Upload-Content-Length'])}
    query = urlencode({'uploadType': 'resumable', 'upload_id': upload_id})
    location = f'{request.base_url}?{query}'
    return '', 200, {'Location': location}


def finish_upload(account, item_id, upload_id):
    with lock:
        pending = uploads.pop(upload_id, None)
    if pending is None or pending['account'] != account or pending['item_id'] != item_id:
        abort(404)
    revision_id = new_id('r')
    path = os.path.join(DATA_DIR, revision_id)
    digest, size = hashlib.md5(), 0
    with open(path, 'wb') as stream:
        while chunk := request.stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
            stream.write(chunk)
    if size != pending['size']:
        abort(400, f'Expected {pending["size"]} bytes, received {size}')
    metadata = pending['metadata']
    with lock:
        if item_id is None:
            mime_type = mimetypes.guess_type(metadata['title'])[0] or 'application/octet-stream'
            item = create_item(account, metadata['title'], mime_type, metadata['parents'][0]['id'])
        else:
            item = owned_item(account, item_id)
            item['version'] += 1
            item['modifiedDate'] = now()
        item['revisions'].append({'id': revision_id, 'path': path, 'size': size, 'md5Checksum': digest.hexdigest(),
                                  'modifiedDate': item['modifiedDate'], 'originalFilename': metadata['title']})
        return jsonify(serialize_item(item))
