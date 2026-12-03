"""Generate the OpenAPI 3.1 contract from production routes, without serving documentation."""
import argparse
import json
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

from .history_routes import HistoryPurgeInput, WorkTagsInput
from .history_thumbnails import MIME_TYPES
from .main import make_app


PUBLIC_API = {('GET', '/api/auth'), ('POST', '/api/auth/setup')}
SIGNED_MEDIA = {'/api/media/{work_id}/{index}', '/api/comment-assets/{asset_id}'}
THUMBNAIL = '/api/browse-history/{event_id}/thumbnail'
COMMENT_EXPORT = '/api/works/{work_id}/comments/export'
CONTRACT_FILE = Path(__file__).resolve().parents[1] / 'docs' / 'openapi.json'

SECURITY_SCHEMES = {
    'AdminBearer': {'type': 'http', 'scheme': 'bearer', 'description': '管理员密钥'},
    'SenderBearer': {
        'type': 'http', 'scheme': 'bearer',
        'description': 'Sender 范围令牌。写操作仍限制请求字段、账号角色和会话归属。',
    },
    'MediaSignedQuery': {
        'type': 'apiKey', 'in': 'query', 'name': 'sig',
        'description': '仅适用于指定媒体 GET/HEAD。还必须附带未过期的 exp，禁止 URL 中携带 Bearer 密钥。',
    },
}
ERROR_BODY = {
    'type': 'object', 'required': ['detail'],
    'properties': {'detail': {'type': 'string'}, 'code': {'type': 'string'}},
    'additionalProperties': True,
}


def _dependency_names(dependant):
    for dependency in dependant.dependencies:
        yield getattr(dependency.call, '__name__', '')
        yield from _dependency_names(dependency)


def _scope(route, method):
    path = route.path_format
    dependencies = set(_dependency_names(route.dependant))
    if path in SIGNED_MEDIA:
        return 'admin-or-signed-media', ['AdminBearer', 'MediaSignedQuery']
    if 'require_admin' in dependencies or 'authorize_playback' in dependencies:
        return 'admin', ['AdminBearer']
    if 'require_sender_or_admin' in dependencies:
        return 'admin-or-sender', ['AdminBearer', 'SenderBearer']
    if path.startswith('/api/') and (method, path) not in PUBLIC_API:
        raise RuntimeError(f'未标注 API 权限范围 {method} {path}')
    if (method, path) == ('POST', '/api/auth/setup'):
        return 'bootstrap', []
    return 'public', []


def _payload(schema):
    return {'required': True, 'content': {'application/json': {'schema': schema}}}


def _binary():
    return {'schema': {'type': 'string', 'format': 'binary'}}


def _describe_operation(op, method, path, scope, schemes):
    op['security'] = [{scheme: []} for scheme in schemes]
    op['x-cloudrift-scope'] = scope
    responses = op['responses']
    errors = {int(status) for status in responses if status.isdecimal() and int(status) >= 400}
    if schemes:
        errors.update((401, 403, 429))
    if path.startswith('/api/'):
        errors.add(422)
    if method in {'PUT', 'POST', 'PATCH', 'DELETE'}:
        errors.add(503)  # StopNewWorkMiddleware returns this during shutdown.
    if scope == 'bootstrap':
        errors.update((409, 429))
    if path in SIGNED_MEDIA:
        op.setdefault('parameters', []).append({
            'name': 'exp', 'in': 'query', 'required': False, 'schema': {'type': 'integer'},
            'description': '使用 MediaSignedQuery 时必填，签名过期时间（Unix 秒）。',
        })
        if path.startswith('/api/media/'):
            op['parameters'].append({
                'name': 'compatible', 'in': 'query', 'schema': {'type': 'boolean', 'default': False},
                'description': '是否请求已准备的兼容播放副本。',
            })
            errors.add(409)
        errors.update((404, 416))
        response = responses['200']
        if method == 'HEAD':
            response.pop('content', None)
        else:
            response['content'] = {'application/octet-stream': _binary()}
        responses['206'] = {'description': 'Partial Content'}
        if method == 'GET':
            responses['206']['content'] = response['content']
    elif path == THUMBNAIL:
        images = {mime: _binary() for mime in MIME_TYPES.values()}
        errors.update((404, 503))
        if method == 'PUT':
            op['requestBody'] = {'required': True, 'content': images,
                                 'description': '单幅位图，最多 48 KiB，以实际图片内容识别格式。'}
            errors.update((413, 507))
        else:
            responses['200']['content'] = images
    elif path == '/api/browse-history/purge':
        op['requestBody'] = _payload(HistoryPurgeInput.model_json_schema())
    elif path == '/api/works/{work_id}/tags' and method == 'PUT':
        op['requestBody'] = _payload(WorkTagsInput.model_json_schema())
    elif path == '/api/author-count':
        errors.add(503)
        properties = {
            'sec_uid': {'type': 'string'},
            'count': {'type': 'integer'},
            'source': {'type': 'string', 'enum': ['upstream', 'cache', 'stale_cache']},
            'cached': {'type': 'boolean'},
            'stale': {'type': 'boolean'},
        }
        responses['200']['content']['application/json']['schema'] = {
            'type': 'object', 'properties': properties, 'required': list(properties),
        }
    elif path == COMMENT_EXPORT:
        responses['200']['content'] = {mime: _binary() for mime in
                                        ('application/json', 'text/csv', 'application/zip')}
        errors.update((404, 409, 416, 503))
    elif path in {'/health', '/livez', '/readyz'}:
        responses['503'] = {'description': 'Service not ready', 'content': {'application/json': {}}}

    for status in sorted(errors):
        response = responses.setdefault(str(status), {'description': HTTPStatus(status).phrase})
        if status == 429 and schemes:
            response['headers'] = {'Retry-After': {'schema': {'type': 'integer'},
                                                  'description': '认证限流时返回的等待秒数。'}}
        if method == 'HEAD':
            response.pop('content', None)
        elif status == 416:  # FileResponse emits an empty/plain-text range error.
            response['content'] = {'text/plain': {'schema': {'type': 'string'}}}
        else:
            response['content'] = {'application/json': {'schema': {'$ref': '#/components/schemas/CloudriftError'}}}


def generate_openapi(app=None):
    if app is None:
        with TemporaryDirectory(prefix='cloudrift-openapi-') as directory:
            root = Path(directory)
            # No deployment config, real data, background workers, or upstream core are needed.
            isolated = make_app(root / 'data', root / 'media', core=object(), _environ={})
            try:
                return generate_openapi(isolated)
            finally:
                isolated.state.media_lookup.close()

    routes = [route for route in app.routes if isinstance(route, APIRoute) and route.include_in_schema]
    schema = get_openapi(title=app.title, version=app.version, openapi_version=app.openapi_version, routes=routes)
    components = schema.setdefault('components', {})
    schemas = components.setdefault('schemas', {})
    schemas['CloudriftError'] = ERROR_BODY
    # FastAPI's default schema is an error list, but Cloudrift's validation handler returns a redacted string.
    schemas.pop('HTTPValidationError', None)
    schemas.pop('ValidationError', None)
    components['securitySchemes'] = SECURITY_SCHEMES

    seen = set()
    for route in routes:
        for method in route.methods or ():
            path = route.path_format
            if (method, path) in seen:
                raise RuntimeError(f'重复注册 API {method} {path}')
            seen.add((method, path))
            scope, schemes = _scope(route, method)
            _describe_operation(schema['paths'][path][method.lower()], method, path, scope, schemes)
    return schema


def render_openapi(app=None):
    return json.dumps(generate_openapi(app), ensure_ascii=False, indent=2, sort_keys=True) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', nargs='?', type=Path, default=CONTRACT_FILE)
    output = parser.parse_args().output
    output.write_text(render_openapi(), encoding='utf-8', newline='\n')

