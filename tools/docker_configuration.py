"""Prepare exclusive private inputs for a new Linux Docker Compose installation.

This command does not contact Docker, initialize stores, download models or start
services. Run it with CPython 3.13 on the Linux Docker host (WSL counts).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import tomllib

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.identity_configuration import render_realm

ROOT = Path(__file__).resolve().parents[1]
# What each choice of "models" turns on. Model names can be overridden in the profile.
MODELS = {
    # Cloud models on Amazon Bedrock; nothing heavy runs on this machine.
    'bedrock': {'embedding_provider': 'bedrock', 'embedding_model': 'cohere.embed-v4:0',
                'embedding_dimension': 1024, 'reranker_provider': 'bedrock',
                'reranker_model': 'cohere.rerank-v3-5:0', 'answer_provider': 'bedrock',
                'answer_model': 'us.anthropic.claude-haiku-5-5', 'answer_max_retries': 2},
    # NVIDIA's hosted models, which allow 30 requests a minute. They think before they
    # answer, and a smaller output limit can run out before the answer starts.
    # Five retries wait a minute in all, which outlasts most busy spells.
    'nvidia': {'openai_base_url': 'https://integrate.api.nvidia.com/v1', 'openai_requests_per_minute': 28,
               'embedding_provider': 'openai', 'embedding_model': 'nvidia/nemotron-3.5-embed-1b',
               'embedding_dimension': 2048, 'reranker_provider': 'nvidia',
               'reranker_model': 'nvidia/nemotron-3.5-rerank-1b', 'answer_provider': 'openai',
               'answer_model': 'nvidia/nemotron-3.5-super-vl-120b-a12b', 'answer_max_retries': 5,
               'answer_timeout_seconds': 120, 'answer_max_output_tokens': 16384},
    # Everything on this machine, from a retained models folder.
    'ollama': {'embedding_provider': 'ollama', 'embedding_model': 'bge-m3', 'embedding_dimension': 1024,
               'reranker_provider': 'none', 'answer_provider': 'ollama',
               'answer_mode': 'local', 'answer_model': 'qwen3:4b', 'answer_timeout_seconds': 240},
    # Any service that speaks the OpenAI API, named in the profile.
    'custom': {'answer_provider': 'openai', 'reranker_provider': 'none', 'answer_max_retries': 4,
               'answer_timeout_seconds': 120, 'answer_max_output_tokens': 8192},
    # No model at all: checks an installation without keys, downloads or cost.
    'diagnostic': {'embedding_provider': 'hash', 'embedding_dimension': 384, 'reranker_provider': 'none',
                   'answer_provider': 'extractive'},
}
# Choices that need an API key: the profile field naming its file, and the setting it fills.
KEYS = {'bedrock': ('bedrock_key_file', 'GRAPHMIND_BEDROCK_API_KEY'),
        'nvidia': ('nvidia_key_file', 'GRAPHMIND_OPENAI_API_KEY')}
REQUIRED = {'schema_version', 'mode', 'models'}
OPTIONAL = {'project_name', 'secret_gid', 'reader_host', 'identity_host', 'acme_email', 'smtp_file',
            'google_file', 'models_dir', 'imports_dir', 'bedrock_key_file', 'nvidia_key_file', 'bedrock_region', 'answer_model', 'embedding_model',
            'reranker_model', 'local_reranker', 'signup', 'monitoring', 'facts', 'answers', 'search', 'ranking', 'gpu'}
LOCAL_PORTS = (8000, 8001)
# Saves typing the long Compose command, and keeps admin commands from restarting anything.
LAUNCHER = """#!/bin/sh
# Docker Compose for this GraphMind installation. "gm admin ..." runs host commands,
# and "gm download-models" fetches the models that run on this computer.
if [ "$1" = admin ]; then
  shift
  set -- run --rm --no-deps admin "$@"
  if [ ! -t 0 ] || [ ! -t 1 ]; then shift; set -- run -T "$@"; fi
fi
{download}exec docker compose --env-file {settings} {compose} "$@"
"""
OLLAMA_IMAGE = 'ollama/ollama:0.34.0'
# Compose mounts the models read-only, so a container that only downloads puts them there.
DOWNLOAD = """if [ "$1" = download-models ]; then
  exec docker run --rm -v {folder}:/root/.ollama/models --entrypoint /bin/sh {image} -c '
    ollama serve >/dev/null 2>&1 &
    for second in $(seq 30); do ollama list >/dev/null 2>&1 && break; sleep 1; done
    for model in {models}; do ollama pull "$model" || exit 1; done
    chmod -R a+rX /root/.ollama/models && touch /root/.ollama/models/.complete'
fi
"""
# Kept in memory only, reachable by this installation's containers, never by the network.
REDIS = """bind 127.0.0.1
port 6379
requirepass {password}
maxmemory 64mb
maxmemory-policy allkeys-lru
save ""
appendonly no
"""


def directory(value):
    if not isinstance(value, str) or not value or any(c in value for c in '\r\n\0$#\"\''):
        raise ValueError('Directory inputs cannot contain controls, quotes or interpolation')
    path = Path(value).expanduser().resolve(strict=True)
    if not path.is_dir():
        raise ValueError('An existing directory is required')
    return path


def hostname(value):
    if not isinstance(value, str) or len(value) > 253 or '.' not in value:
        raise ValueError('Supply two distinct public DNS hostnames')
    labels = value.split('.')
    if any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels):
        raise ValueError('Use lowercase DNS hostnames without URL/path/port syntax')
    if all(label.isdigit() for label in labels) or value.endswith('.localhost'):
        raise ValueError('Public mode uses public DNS and validating HTTPS')
    return value


def key_text(path):
    key = Path(path).read_text(encoding='utf-8').strip()
    if not re.fullmatch(r'[\x21-\x7e]{20,4096}', key):
        raise ValueError('The key file must contain only the API key')
    return key


def uses_ollama(profile):
    return profile['models'] == 'ollama' or (profile['models'] == 'custom' and profile.get('search') == 'ollama')


def model_service(profile, name, required, optional=()):
    """One entry of a "custom" profile: which service and model do one job."""
    value = profile.get(name)
    if not isinstance(value, dict) or not set(required) <= set(value) <= {*required, *optional}:
        allowed = ', '.join(optional)
        raise ValueError(f'{name} needs ' + ', '.join(required) + (f', and may set {allowed}' if allowed else ''))
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:@+-]*', str(value['model'])):
        raise ValueError('Supply plain model identifiers')
    if 'base_url' in value and not re.fullmatch(r'https://[^\s@?#"\'$]+', str(value['base_url'])):
        raise ValueError(f'{name} needs a base_url such as https://api.example.com/v1')
    for number, least in (('dimension', 32), ('requests_per_minute', 0)):
        if number in value and (type(value[number]) is not int or value[number] < least):
            raise ValueError(f'{name} needs a whole number for {number}')
    return value


def custom_models(profile):
    answers = model_service(profile, 'answers', ('base_url', 'model', 'key_file'), ('requests_per_minute',))
    values = {'openai_base_url': answers['base_url'], 'answer_model': answers['model'],
              'openai_requests_per_minute': answers.get('requests_per_minute', 0)}
    secret = {'GRAPHMIND_OPENAI_API_KEY': key_text(answers['key_file'])}
    if profile.get('search') == 'ollama':
        values.update({key: value for key, value in MODELS['ollama'].items() if key.startswith('embedding_')})
    else:
        search = model_service(profile, 'search', ('model', 'dimension'), ('base_url', 'key_file'))
        values.update(embedding_provider='openai', embedding_model=search['model'],
                      embedding_model_id=search['model'], embedding_dimension=search['dimension'])
        if ('base_url' in search) != ('key_file' in search):
            raise ValueError('search on a service of its own needs both base_url and key_file')
        if 'key_file' in search:
            values['embedding_base_url'] = search['base_url']
            secret['GRAPHMIND_EMBEDDING_API_KEY'] = key_text(search['key_file'])
    if profile.get('ranking') is not None:
        ranking = model_service(profile, 'ranking', ('base_url', 'model', 'key_file'))
        values.update(reranker_provider='cohere', reranker_base_url=ranking['base_url'],
                      reranker_model=ranking['model'])
        secret['GRAPHMIND_RERANKER_API_KEY'] = key_text(ranking['key_file'])
    return values, secret


def model_settings(profile):
    """Settings for the chosen models, plus the API key when one is needed."""
    if profile['models'] not in MODELS:
        raise ValueError('models must be bedrock, nvidia, ollama, custom or diagnostic')
    values, secret = dict(MODELS[profile['models']]), {}
    if profile['models'] == 'custom':
        chosen, secret = custom_models(profile)
        values.update(chosen)
    elif any(profile.get(name) is not None for name in ('answers', 'search', 'ranking')):
        raise ValueError('answers, search and ranking belong to custom models')
    for key in ('answer_model', 'embedding_model', 'reranker_model'):
        if profile.get(key) is not None:
            if not isinstance(profile[key], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:@+-]*', profile[key]):
                raise ValueError('Supply plain model identifiers')
            values[key] = profile[key]
    if profile.get('local_reranker'):  # More careful ranking, but minutes per answer without a fast CPU.
        if profile['local_reranker'] is not True or profile['models'] != 'ollama':
            raise ValueError('local_reranker is true or false, and only with ollama models')
        values.update(reranker_provider='local', reranker_dir='/models/reranker')
    if profile['models'] == 'bedrock':
        values['bedrock_region'] = profile.get('bedrock_region') or 'us-west-2'
    if profile['models'] in KEYS:
        field, setting = KEYS[profile['models']]
        values['embedding_model_id'] = values['embedding_model']
        if not profile.get(field):
            raise ValueError(f'These models need {field}, a private file holding only the API key')
        secret[setting] = key_text(profile[field])
    if profile.get('facts') is not None:  # Reads every uploaded passage with a model named here in full.
        facts = profile['facts']
        if facts == 'ollama':  # The model on this computer, which lets questions go first.
            if profile['models'] != 'ollama':
                raise ValueError('facts can be read by ollama only when ollama answers too')
            return {**values, 'facts_provider': 'ollama'}, secret
        names = {'base_url', 'model', 'key_file'}
        if not isinstance(facts, dict) or not names <= set(facts) <= names | {'requests_per_minute'}:
            raise ValueError('facts needs base_url, model and key_file, and may set requests_per_minute')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:@+-]*', str(facts['model'])):
            raise ValueError('Supply plain model identifiers')
        values.update(facts_base_url=facts['base_url'], facts_model=facts['model'],
                      facts_requests_per_minute=facts.get('requests_per_minute', 0))
        secret['GRAPHMIND_FACTS_API_KEY'] = key_text(facts['key_file'])
    return values, secret


def endpoints(profile):
    """Where people and apps reach this installation."""
    if profile['mode'] == 'local':
        app, sign_in = LOCAL_PORTS
        return {'reader_url': f'http://localhost:{app}', 'identity_url': f'http://localhost:{sign_in}',
                'reader_host': 'localhost', 'identity_host': 'identity.graphmind.internal',
                # Reachable from this computer only.
                'bind': '127.0.0.1', 'ports': LOCAL_PORTS, 'email': 'unused@graphmind.invalid'}
    if profile['mode'] != 'public':
        raise ValueError('mode must be local or public')
    reader, identity = hostname(profile.get('reader_host')), hostname(profile.get('identity_host'))
    if reader == identity:
        raise ValueError('Reader and identity hostnames must differ')
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', profile.get('acme_email') or ''):
        raise ValueError('An ACME contact email is required')
    return {'reader_url': 'https://' + reader, 'identity_url': 'https://' + identity,
            'reader_host': reader, 'identity_host': identity, 'bind': '0.0.0.0', 'ports': (80, 443),
            'email': profile['acme_email']}


def secret_group(profile):
    """The group whose containers may read the private files: yours, unless you are root."""
    return profile['secret_gid'] if 'secret_gid' in profile else os.getgid() or 1000


def dotenv(values):
    return ''.join(key + '=' + json.dumps(str(value), ensure_ascii=True) + '\n'
                   for key, value in values.items()).encode()


def smtp_settings(path):
    values = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(values, dict) or not {'host', 'port', 'from', 'starttls', 'ssl', 'auth'} <= values.keys():
        raise ValueError('SMTP JSON needs host/port/from/starttls/ssl/auth')
    if not all(isinstance(v, str) and '\n' not in v and '\r' not in v for v in values.values()):
        raise ValueError('SMTP settings must be single-line strings')
    if values['starttls'] not in {'true', 'false'} or values['ssl'] not in {'true', 'false'}:
        raise ValueError('SMTP TLS flags must be true or false')
    if (values['starttls'] == 'true') == (values['ssl'] == 'true'):
        raise ValueError('Choose STARTTLS or implicit TLS for the public signup profile')
    if not values['port'].isdigit() or not 1 <= int(values['port']) <= 65535:
        raise ValueError('Invalid SMTP port')
    if not values['host'] or '@' not in values['from'] or values['auth'] not in {'true', 'false'}:
        raise ValueError('Invalid SMTP host/from/auth')
    if values['auth'] == 'true' and (not values.get('user') or not values.get('password')
                                   or values['password'] == 'REPLACE_IN_A_PRIVATE_COPY'):
        raise ValueError('Authenticated SMTP needs private credentials')
    return values


def render(profile, output):
    if not REQUIRED <= set(profile) <= REQUIRED | OPTIONAL or profile['schema_version'] != 2:
        raise ValueError('Expected a schema_version 2 Docker profile')
    project = profile.get('project_name', 'graphmind')
    if not isinstance(project, str) or not re.fullmatch(r'graphmind(?:-[a-z0-9][a-z0-9-]{0,39})?', project):
        raise ValueError('Use a new graphmind or graphmind-... Compose project')
    place = endpoints(profile)
    models, model_secret = model_settings(profile)
    gid = secret_group(profile)
    if type(gid) is not int or not 1 <= gid < 2**31:
        raise ValueError('secret_gid must be a non-root supplementary group ID')
    signup = profile.get('signup', False)
    if type(signup) is not bool or (signup and not profile.get('smtp_file')):
        raise ValueError('signup must be true or false; public registration needs smtp_file')
    monitoring = profile.get('monitoring', False)
    if type(monitoring) is not bool:
        raise ValueError('monitoring must be true or false')
    gpu = profile.get('gpu', False)
    if type(gpu) is not bool or (gpu and not uses_ollama(profile)):
        raise ValueError('gpu is true or false, and only for models on this computer')
    output = Path(output).resolve()
    if any(c in output.as_posix() for c in '\r\n\0$#\"\''):
        raise ValueError('Private output path cannot contain interpolation or controls')
    # A folder that is not named is created empty beside the private settings.
    folders = {key: directory(profile[key + '_dir']) if profile.get(key + '_dir') else output / key
               for key in ('models', 'imports')}
    if uses_ollama(profile) and (profile.get('models_dir') or profile.get('local_reranker')) and any(
            not (folders['models'] / part).is_dir()
            for part in (('ollama', 'reranker') if profile.get('local_reranker') else ('ollama',))):
        raise ValueError('models_dir needs a retained ollama folder, and reranker if local_reranker is on')
    named = [folders[key] for key in ('models', 'imports') if profile.get(key + '_dir')]
    paths = [output, *named]
    if any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(paths) for b in paths[i+1:]):
        raise ValueError('Models/imports/private configuration must be separate directories')
    values = {
        'GRAPHMIND_PUBLIC_BASE_URL': place['reader_url'],
        'GRAPHMIND_IDENTITY_ISSUER_URL': place['identity_url'] + '/realms/graphmind',
        'GRAPHMIND_IDENTITY_MCP_AUDIENCE': place['reader_url'] + '/mcp',
        'GRAPHMIND_IDENTITY_BROWSER_CLIENT_SECRET': secrets.token_urlsafe(36),
        'GRAPHMIND_IDENTITY_RESOURCE_CLIENT_SECRET': secrets.token_urlsafe(36),
        'GRAPHMIND_IDENTITY_ADMIN_CLIENT_SECRET': secrets.token_urlsafe(36),
        'GRAPHMIND_IDENTITY_FLOW_SIGNING_KEY': secrets.token_urlsafe(48),
        'NEO4J_PASSWORD': secrets.token_urlsafe(36),
        'GRAPHMIND_REDIS_PASSWORD': secrets.token_urlsafe(36),
    }
    values.update(model_secret)
    substitutions = {**values, 'GRAPHMIND_GOOGLE_CLIENT_ID': '', 'GRAPHMIND_GOOGLE_CLIENT_SECRET': ''}
    google = None
    if profile.get('google_file'):
        google = json.loads(Path(profile['google_file']).read_text(encoding='utf-8-sig'))
        if set(google) != {'clientId', 'clientSecret'} or not all(isinstance(v, str) and v for v in google.values()):
            raise ValueError('Google JSON needs clientId and clientSecret')
        substitutions.update(GRAPHMIND_GOOGLE_CLIENT_ID=google['clientId'],
                             GRAPHMIND_GOOGLE_CLIENT_SECRET=google['clientSecret'])
    realm = render_realm((ROOT / 'deploy/keycloak/graphmind-realm.template.json').read_text(encoding='utf-8'), substitutions)
    realm['registrationAllowed'] = signup
    if profile.get('smtp_file'):
        realm['smtpServer'] = smtp_settings(profile['smtp_file'])
    if google:
        next(provider for provider in realm['identityProviders'] if provider['alias'] == 'google')['enabled'] = True
    settings = tomllib.loads((ROOT / 'config/graphmind.example.toml').read_text(encoding='utf-8-sig'))['graphmind']
    settings.update(data_dir='/var/lib/graphmind', allowed_import_roots=['/imports'],
        enabled_engines=['graphmind'], retrieval_profile='hybrid', retrieval_graph_scope='document',
        chroma_mode='http', chroma_host='127.0.0.1', chroma_port=18001,
        ollama_base_url='http://127.0.0.1:11434', embedding_base_url='http://127.0.0.1:11434',
        answer_max_retries=0,
        # One graphics card answers one question at a time; a hosted service answers several.
        max_concurrent_queries=1 if profile['models'] == 'ollama' else 4,
        redis_url='redis://127.0.0.1:6379/0', metrics_port=18002,
        neo4j_uri='bolt://127.0.0.1:7687', public_base_url=values['GRAPHMIND_PUBLIC_BASE_URL'],
        identity_issuer_url=values['GRAPHMIND_IDENTITY_ISSUER_URL'],
        identity_mcp_audience=values['GRAPHMIND_IDENTITY_MCP_AUDIENCE'],
        browser_cookie_secure=profile['mode'] == 'public', signup_enabled=signup)
    settings.update(models)
    toml = '[graphmind]\n' + ''.join(key + ' = ' + json.dumps(value) + '\n' for key, value in settings.items())
    reader_env = {key: value for key, value in values.items() if key != 'GRAPHMIND_IDENTITY_ADMIN_CLIENT_SECRET'}
    admin_env = {key: values[key] for key in ('GRAPHMIND_IDENTITY_ADMIN_CLIENT_SECRET', 'NEO4J_PASSWORD',
                                              'GRAPHMIND_REDIS_PASSWORD', *model_secret)}
    reranking = bool(profile.get('local_reranker'))
    compose = {
        'COMPOSE_PROJECT_NAME': project, 'GRAPHMIND_CONFIG_DIR': output.as_posix(),
        'COMPOSE_PROFILES': 'redis,ollama' if uses_ollama(profile) else 'redis',
        'GRAPHMIND_REQUIREMENTS': 'local' if reranking else 'hosted',
        'GRAPHMIND_APP_MEMORY': '6g' if reranking else '2g',
        'GRAPHMIND_MODELS_DIR': folders['models'].as_posix(), 'GRAPHMIND_IMPORTS_DIR': folders['imports'].as_posix(),
        'GRAPHMIND_READER_URL': place['reader_url'], 'GRAPHMIND_IDENTITY_URL': place['identity_url'],
        'GRAPHMIND_READER_HOST': place['reader_host'], 'GRAPHMIND_IDENTITY_HOST': place['identity_host'],
        'GRAPHMIND_BIND_IP': place['bind'], 'GRAPHMIND_PORT_A': place['ports'][0],
        'GRAPHMIND_PORT_B': place['ports'][1],
        'GRAPHMIND_ACME_EMAIL': place['email'], 'GRAPHMIND_SECRET_GID': str(gid),
    }
    # Under Windows, Linux reaches the graphics card through a device of its own.
    graphics = 'compose.gpu-wsl.yaml' if Path('/dev/dxg').exists() else 'compose.gpu.yaml'
    compose_files = ['compose.yaml', *(['compose.monitoring.yaml'] if monitoring else []), *([graphics] if gpu else [])]
    download = DOWNLOAD.format(
        folder=shlex.quote((folders['models'] / 'ollama').as_posix()), image=OLLAMA_IMAGE,
        models=' '.join(sorted({settings['embedding_model'],
                                *([settings['answer_model']] if profile['models'] == 'ollama' else [])})),
    ) if uses_ollama(profile) else ''
    return {
        'reader.toml': toml.encode(), 'reader.env': dotenv(reader_env),
        'host-admin.env': dotenv(admin_env), 'neo4j.env': dotenv({'NEO4J_AUTH': 'neo4j/' + values['NEO4J_PASSWORD']}),
        'postgres-password': secrets.token_urlsafe(36).encode(),
        'keycloak-bootstrap-password': secrets.token_urlsafe(36).encode(),
        'redis.conf': REDIS.format(password=values['GRAPHMIND_REDIS_PASSWORD']).encode(),
        **({'grafana-password': secrets.token_urlsafe(18).encode()} if monitoring else {}),
        'realm-import.json': (json.dumps(realm, indent=2) + '\n').encode(),
        'compose.env': dotenv(compose),
        'gm': LAUNCHER.format(download=download, settings=shlex.quote((output / 'compose.env').as_posix()),
                              compose=' '.join('-f ' + shlex.quote((ROOT / 'deploy/docker' / name).as_posix())
                                               for name in compose_files)).encode(),
    }


def quick_profile(models, key_file=None, models_dir=None, monitoring=False, *, base_url=None, answer_model=None,
                  search_model=None, dimension=None, facts=False, facts_limit=None, gpu=False):
    """The smallest profile: this computer only, with one choice of models."""
    profile = {'schema_version': 2, 'mode': 'local', 'models': models}
    if models == 'custom':
        if not (base_url and answer_model and key_file):
            raise ValueError('custom models need --base-url, --answer-model and --key-file')
        if bool(search_model) != bool(dimension):
            raise ValueError('--search-model and --dimension go together')
        profile['answers'] = {'base_url': base_url, 'model': answer_model, 'key_file': key_file}
        # Without a search model there, one runs on this computer.
        profile['search'] = {'model': search_model, 'dimension': dimension} if search_model else 'ollama'
    elif base_url or search_model or dimension:
        raise ValueError('--base-url, --search-model and --dimension are for custom models')
    elif answer_model:
        profile['answer_model'] = answer_model
    if facts:  # The answering model reads facts too, named again in full.
        if models == 'ollama':
            profile['facts'] = 'ollama'
        elif models in ('nvidia', 'custom'):
            profile['facts'] = {'base_url': base_url or MODELS['nvidia']['openai_base_url'],
                                'model': answer_model or MODELS['nvidia']['answer_model'], 'key_file': key_file}
            if facts_limit:
                profile['facts']['requests_per_minute'] = facts_limit
        else:
            raise ValueError('--facts needs nvidia, ollama or custom models')
    if gpu:
        profile['gpu'] = True
    if key_file and models != 'custom':
        if models not in KEYS:
            raise ValueError(f'{models} models need no key file')
        profile[KEYS[models][0]] = key_file
    if models_dir:
        profile['models_dir'] = models_dir
    if monitoring:
        profile['monitoring'] = True
    return profile


def prepare(profile, output):
    output = Path(output).resolve()
    if output.exists() or output.is_symlink():
        raise FileExistsError('Existing private configuration is preserved; choose a new directory')
    files = render(profile, output)
    output.mkdir(mode=0o700)  # Exclusive; retries cannot rotate retained credentials.
    os.chmod(output, 0o700)
    for name, content in files.items():
        target = output / name
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
        if hasattr(os, 'chown'):
            os.chown(target, -1, secret_group(profile))
        os.chmod(target, 0o750 if name == 'gm' else 0o640)
    for key in ('models', 'imports'):
        if not profile.get(key + '_dir'):
            (output / key).mkdir()
    if uses_ollama(profile) and not profile.get('models_dir'):
        (output / 'models' / 'ollama').mkdir()
    place = endpoints(profile)
    report = {'schema_version': 2, 'project_name': profile.get('project_name', 'graphmind'), 'mode': profile['mode'],
              'models': profile['models'], 'configuration_directory': str(output),
              'app': place['reader_url'], 'sign_in': place['identity_url'], 'files_written': sorted(files)}
    (output / 'preparation.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='NEW private directory; never overwrite an existing deployment')
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--models', choices=sorted(MODELS), help='quick setup on this computer')
    choice.add_argument('--profile', type=Path, help='JSON file for anything else; see profile.example.json')
    parser.add_argument('--key-file', help='file holding only the API key, for bedrock, nvidia or custom')
    parser.add_argument('--base-url', help="address of any service that speaks the OpenAI API, for custom")
    parser.add_argument('--answer-model', help='model that answers, instead of the usual one')
    parser.add_argument('--search-model', help="that service's embedding model; without one, search runs here")
    parser.add_argument('--dimension', type=int, help="how many numbers that model's vectors hold")
    parser.add_argument('--facts', action='store_true', help='also connect facts across files; reads every passage')
    parser.add_argument('--facts-limit', type=int, help='requests a minute for reading facts; none means no limit')
    parser.add_argument('--gpu', action='store_true', help="use this computer's NVIDIA graphics card, for ollama")
    parser.add_argument('--models-dir', help='retained models, for ollama')
    parser.add_argument('--monitoring', action='store_true', help='add Grafana charts on http://localhost:3000')
    args = parser.parse_args()
    quick = {name: getattr(args, name) for name in ('key_file', 'models_dir', 'monitoring', 'base_url', 'answer_model',
                                                    'search_model', 'dimension', 'facts', 'facts_limit', 'gpu')}
    if args.profile and any(quick.values()):
        parser.error('Put every other choice inside the profile')
    if sys.platform != 'linux':
        parser.error('Prepare real secrets on the Linux Docker host so directory modes/group ownership are enforced')
    try:
        profile = (json.loads(args.profile.read_text(encoding='utf-8-sig')) if args.profile
                   else quick_profile(args.models, **quick))
        result = prepare(profile, args.output)
    except FileExistsError:
        parser.exit(2, f'{args.output} already exists and was left alone; choose a new folder.\n')
    except ValueError as exc:  # These messages are written here and never hold a credential.
        reason = 'the profile is not valid JSON' if isinstance(exc, (json.JSONDecodeError, UnicodeError)) else exc
        parser.exit(2, f'Nothing was set up: {reason}.\n')
    except (OSError, KeyError, TypeError):
        parser.exit(2, 'Docker configuration failed; check the profile and its paths. Partial output is preserved.\n')
    print(json.dumps(result, indent=2))  # Paths and addresses only; never credentials.


if __name__ == '__main__':
    main()
