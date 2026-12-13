"""Dropbox OAuth 2.0 and API v2 endpoints used by RDM and WaterButler."""
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone

from flask import Blueprint, Response, abort, jsonify, request

from oauth import OAuthServer, ids, lock, new_id

blueprint = Blueprint('dropbox', __name__)
DATA_DIR = tempfile.mkdtemp(prefix='dropbox-')
BLOCK_SIZE = 4 * 1024 * 1024
ACCOUNTS = {
    'dropbox-user-1': {'account_id': 'dbid:' + 'A' * 34 + '1', 'name': 'Dropbox User 1', 'folder': 'e2e-folder-1'},
    'dropbox-user-2': {'account_id': 'dbid:' + 'A' * 34 + '2', 'name': 'Dropbox User 2', 'folder': 'e2e-folder-2'},
}

# Dropbox access tokens last four hours. RDM refreshes only tokens that expire within two hours, so it hands
# WaterButler the same token for both ends of a move, which WaterButler needs to move within one storage.
oauth = OAuthServer(blueprint, ACCOUNTS, '/oauth2/authorize', '/oauth2/token', expires_in=4 * 60 * 60,
                    rotate_refresh_token=False)
# Entries are keyed by (account, lower-cased path) because Dropbox paths are case-insensitive.
entries = {}


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parent_of(path):
    return path.rsplit('/', 1)[0]


def create_entry(account, path, folder):
    entries[(account, path.lower())] = {'id': new_id('id:'), 'path_display': path, 'folder': folder, 'revisions': []}
    return entries[(account, path.lower())]


for _account, _info in ACCOUNTS.items():
    create_entry(_account, '/' + _info['folder'], folder=True)


def serialize(entry, revision=None):
    data = {'name': entry['path_display'].rsplit('/', 1)[1], 'id': entry['id'],
            'path_lower': entry['path_display'].lower(), 'path_display': entry['path_display']}
    if entry['folder']:
        return {'.tag': 'folder', **data}
    revision = revision or entry['revisions'][-1]
    return {'.tag': 'file', **data, 'client_modified': revision['server_modified'],
            'server_modified': revision['server_modified'], 'rev': revision['rev'], 'size': revision['size'],
            'content_hash': revision['content_hash'], 'is_downloadable': True}


def error(tag, detail):
    return jsonify(error_summary=f'{tag}/{detail[".tag"]}/', error={'.tag': tag, tag: detail}), 409


def not_found(tag):
    return error(tag, {'.tag': 'not_found'})


def lookup(account, path):
    """Return the entry and revision for a path or a ``rev:`` reference, or ``(None, None)``."""
    if path.startswith('rev:'):
        for (owner, _), entry in entries.items():
            for revision in entry['revisions']:
                if owner == account and revision['rev'] == path[4:]:
                    return entry, revision
        return None, None
    return entries.get((account, path.lower())), None


def is_folder(account, path):
    return path == '' or (account, path.lower()) in entries and entries[(account, path.lower())]['folder']


def subtree(account, path):
    prefix = path.lower()
    return [key for key in entries if key[0] == account and (key[1] == prefix or key[1].startswith(prefix + '/'))]


@blueprint.post('/2/users/get_current_account')
def get_current_account():
    account = oauth.account_of_request()
    info = ACCOUNTS[account]
    return jsonify({
        'account_id': info['account_id'],
        'name': {'given_name': info['name'], 'surname': '', 'familiar_name': info['name'],
                 'display_name': info['name'], 'abbreviated_name': info['name'][:2]},
        'email': f'{account}@example.com', 'email_verified': True, 'disabled': False, 'locale': 'en',
        'referral_link': f'{request.host_url}referrals/{account}', 'is_paired': False,
        'account_type': {'.tag': 'basic'},
        'root_info': {'.tag': 'user', 'root_namespace_id': account, 'home_namespace_id': account},
    })


@blueprint.post('/2/auth/token/revoke')
def revoke_token():
    oauth.account_of_request()
    return jsonify(None)


@blueprint.post('/2/files/list_folder')
def list_folder():
    account = oauth.account_of_request()
    path = request.get_json()['path']
    with lock:
        if not is_folder(account, path):
            return not_found('path')
        children = [serialize(entry) for (owner, key), entry in entries.items()
                    if owner == account and parent_of(key) == path.lower()]
    return jsonify(entries=children, cursor='end-of-listing', has_more=False)


@blueprint.post('/2/files/get_metadata')
def get_metadata():
    account = oauth.account_of_request()
    with lock:
        entry, revision = lookup(account, request.get_json()['path'])
        if entry is None:
            return not_found('path')
        return jsonify(serialize(entry, revision))


@blueprint.post('/2/files/create_folder_v2')
def create_folder():
    account = oauth.account_of_request()
    path = request.get_json()['path']
    with lock:
        if (account, path.lower()) in entries:
            return error('path', {'.tag': 'conflict', 'conflict': {'.tag': 'folder'}})
        if not is_folder(account, parent_of(path)):
            return not_found('path')
        return jsonify(metadata=serialize(create_entry(account, path, folder=True)))


@blueprint.post('/2/files/delete_v2')
def delete():
    account = oauth.account_of_request()
    path = request.get_json()['path']
    with lock:
        entry, _ = lookup(account, path)
        if entry is None:
            return not_found('path_lookup')
        metadata = serialize(entry)
        for key in subtree(account, path):
            del entries[key]
        return jsonify(metadata=metadata)


def relocate(copy):
    account = oauth.account_of_request()
    body = request.get_json()
    source, destination = body['from_path'], body['to_path']
    with lock:
        if (account, source.lower()) not in entries:
            return not_found('from_lookup')
        if (account, destination.lower()) in entries:
            kind = 'folder' if entries[(account, destination.lower())]['folder'] else 'file'
            return error('to', {'.tag': 'conflict', 'conflict': {'.tag': kind}})
        if not is_folder(account, parent_of(destination)):
            return not_found('to')
        for key in sorted(subtree(account, source), key=lambda key: key[1]):
            entry = entries[key] if copy else entries.pop(key)
            path = destination + entry['path_display'][len(source):]
            if copy:
                entry = dict(entry, id=new_id('id:'),
                             revisions=[dict(revision, rev=f'{next(ids):09x}') for revision in entry['revisions']])
            entries[(account, path.lower())] = dict(entry, path_display=path)
        return jsonify(metadata=serialize(entries[(account, destination.lower())]))


@blueprint.post('/2/files/move_v2')
def move():
    return relocate(copy=False)


@blueprint.post('/2/files/copy_v2')
def copy():
    return relocate(copy=True)


@blueprint.post('/2/files/list_revisions')
def list_revisions():
    account = oauth.account_of_request()
    body = request.get_json()
    with lock:
        entry, _ = lookup(account, body['path'])
        if entry is None:
            return not_found('path')
        revisions = [serialize(entry, revision) for revision in reversed(entry['revisions'])][:body['limit']]
    return jsonify(is_deleted=False, entries=revisions)


@blueprint.post('/2/files/upload')
def upload():
    account = oauth.account_of_request()
    arg = json.loads(request.headers['Dropbox-API-Arg'])
    path, mode = arg['path'], arg.get('mode', 'add')
    if mode not in ('add', 'overwrite'):
        abort(400, f'Unsupported mode: {mode}')
    rev = f'{next(ids):09x}'
    stored = os.path.join(DATA_DIR, rev)
    block_hashes, size = b'', 0
    with open(stored, 'wb') as stream:
        while block := request.stream.read(BLOCK_SIZE):
            block_hashes += hashlib.sha256(block).digest()
            size += len(block)
            stream.write(block)
    if size != int(request.headers['Content-Length']):
        abort(400, f'Expected {request.headers["Content-Length"]} bytes, received {size}')
    with lock:
        entry = entries.get((account, path.lower()))
        if entry is not None and (entry['folder'] or mode == 'add'):
            kind = 'folder' if entry['folder'] else 'file'
            return jsonify(error_summary='path/conflict/', error={
                '.tag': 'path', 'reason': {'.tag': 'conflict', 'conflict': {'.tag': kind}}, 'upload_session_id': ''}), 409
        if not is_folder(account, parent_of(path)):
            return not_found('path')
        entry = entry or create_entry(account, path, folder=False)
        entry['revisions'].append({'rev': rev, 'stored': stored, 'size': size, 'server_modified': now(),
                                   'content_hash': hashlib.sha256(block_hashes).hexdigest()})
        return jsonify(serialize(entry))


@blueprint.post('/2/files/download')
def download():
    account = oauth.account_of_request()
    with lock:
        entry, revision = lookup(account, json.loads(request.headers['Dropbox-API-Arg'])['path'])
        if entry is None or entry['folder']:
            return not_found('path')
        revision = revision or entry['revisions'][-1]
        headers = {'Dropbox-API-Result': json.dumps(serialize(entry, revision))}
    start, end, status = 0, revision['size'], 200
    if request.range is not None:
        start, end = request.range.range_for_length(revision['size'])
        headers['Content-Range'] = request.range.to_content_range_header(revision['size'])
        status = 206

    def generate():
        with open(revision['stored'], 'rb') as stream:
            stream.seek(start)
            remaining = end - start
            while remaining and (chunk := stream.read(min(remaining, 1024 * 1024))):
                remaining -= len(chunk)
                yield chunk

    headers['Content-Length'] = str(end - start)
    return Response(generate(), status, headers, content_type='application/octet-stream')
