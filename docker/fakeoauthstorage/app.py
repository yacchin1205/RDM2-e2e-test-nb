"""FakeOAuthStorage serves the OAuth and storage API of the provider named by FAKEOAUTHSTORAGE_PROVIDER."""
import importlib
import os

from flask import Flask, jsonify

app = Flask(__name__)
app.register_blueprint(importlib.import_module(os.environ['FAKEOAUTHSTORAGE_PROVIDER']).blueprint)


@app.get('/')
def home():
    return '<title>FakeOAuthStorage</title><h1>FakeOAuthStorage</h1>'


@app.errorhandler(400)
@app.errorhandler(401)
@app.errorhandler(404)
def error(exception):
    return jsonify(error={'code': exception.code, 'message': exception.description}), exception.code
