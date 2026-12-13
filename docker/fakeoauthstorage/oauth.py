"""OAuth 2.0 authorization code flow shared by the fake storage providers."""
import os
import secrets
import threading
from datetime import datetime, timezone
from itertools import count
from urllib.parse import urlencode

from flask import abort, jsonify, redirect, render_template_string, request

CLIENT_ID = os.environ['FAKEOAUTHSTORAGE_CLIENT_ID']
CLIENT_SECRET = os.environ['FAKEOAUTHSTORAGE_CLIENT_SECRET']
REDIRECT_URI = os.environ['FAKEOAUTHSTORAGE_REDIRECT_URI']

lock = threading.Lock()
ids = count(1)


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def new_id(prefix):
    return f'{prefix}{next(ids):08d}'


class OAuthServer:
    """Issues codes and tokens for the accounts of one provider and resolves bearer tokens to accounts."""

    def __init__(self, blueprint, accounts, authorize_path, token_path, expires_in, rotate_refresh_token):
        self.accounts = accounts
        self.expires_in = expires_in
        self.rotate_refresh_token = rotate_refresh_token
        self.codes = {}
        self.access_tokens = {}
        self.refresh_tokens = {}
        blueprint.add_url_rule(authorize_path, view_func=self.authorize, methods=['GET', 'POST'])
        blueprint.add_url_rule(token_path, view_func=self.token, methods=['POST'])

    def authorize(self):
        if request.args['client_id'] != CLIENT_ID or request.args['redirect_uri'] != REDIRECT_URI:
            abort(400)
        if request.args['response_type'] != 'code':
            abort(400)
        if request.method == 'GET':
            return render_template_string(
                '<title>FakeOAuthStorage</title><h1>Choose an account</h1>'
                '<form method="post">{% for key, info in accounts.items() %}'
                '<button type="submit" name="account" value="{{key}}">{{info.name}}</button>'
                '{% endfor %}</form>', accounts=self.accounts)
        account = request.form['account']
        if account not in self.accounts:
            abort(400)
        code = secrets.token_urlsafe(32)
        with lock:
            self.codes[code] = account
        return redirect(REDIRECT_URI + '?' + urlencode({'state': request.args['state'], 'code': code}))

    def token(self):
        auth = request.authorization
        client_id, client_secret = (auth.username, auth.password) if auth else (
            request.form['client_id'], request.form['client_secret'])
        if client_id != CLIENT_ID or not secrets.compare_digest(client_secret, CLIENT_SECRET):
            abort(401)
        grant_type = request.form['grant_type']
        with lock:
            if grant_type == 'authorization_code':
                if request.form['redirect_uri'] != REDIRECT_URI:
                    abort(400)
                account = self.codes.pop(request.form['code'], None)
                refresh = None
            elif grant_type == 'refresh_token':
                refresh = request.form['refresh_token']
                account = self.refresh_tokens.get(refresh)
            else:
                abort(400)
            if account is None:
                return jsonify(error='invalid_grant'), 400
            access = secrets.token_urlsafe(32)
            self.access_tokens[access] = account
            response = {'access_token': access, 'token_type': 'Bearer', 'expires_in': self.expires_in}
            if refresh is None or self.rotate_refresh_token:
                if refresh is not None:
                    del self.refresh_tokens[refresh]
                response['refresh_token'] = secrets.token_urlsafe(32)
                self.refresh_tokens[response['refresh_token']] = account
            return jsonify(response)

    def account_of_token(self, token):
        account = self.access_tokens.get(token)
        if account is None:
            abort(401)
        return account

    def account_of_request(self):
        scheme, _, token = request.headers.get('Authorization', '').partition(' ')
        if scheme.lower() != 'bearer':
            abort(401)
        return self.account_of_token(token)
