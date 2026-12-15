"""Container deployment contracts; these tests do not run Docker or models."""
import copy
import importlib.util
import json
import os
import re
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import yaml

from graphmind.config import Settings
from tests.support.paths import REPOSITORY
from tools.docker_configuration import MODELS, OLLAMA_IMAGE, prepare, quick_profile, render
from tools.identity_configuration import render_realm

DEPLOY = REPOSITORY / 'deploy/docker'


def module(name):
    spec = importlib.util.spec_from_file_location('docker_' + name, DEPLOY / (name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


class DockerConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name).resolve()
        self.root = root
        smtp = {'host': 'smtp.example.test', 'port': '587', 'from': 'sender@example.test',
                'auth': 'true', 'user': 'sender@example.test', 'password': 'test-smtp-password',
                'starttls': 'true', 'ssl': 'false'}
        (root / 'smtp.json').write_text(json.dumps(smtp))
        (root / 'bedrock-key').write_text('fixture-bedrock-key-value\n')
        self.profile = json.loads((DEPLOY / 'profile.example.json').read_text())
        self.profile.update(bedrock_key_file=str(root / 'bedrock-key'),
            secret_gid=os.getgid() if hasattr(os, 'getgid') and os.getgid() else 1000)
        self.public = {**self.profile, 'mode': 'public', 'reader_host': 'rag.example.com',
                       'identity_host': 'auth.example.com', 'acme_email': 'operator@example.com'}

    def load(self, output):
        return Settings.load(config_path=output / 'reader.toml', dotenv_path=output / 'reader.env', environ={})

    def test_generated_config_uses_existing_settings_and_separates_reader_admin_bootstrap(self):
        output = self.root / 'new-private'
        report = prepare(self.profile, output)
        settings = self.load(output)
        settings.validate(require_identity_secrets=True, require_neo4j_secret=True)
        self.assertEqual(settings.enabled_engines, ('graphmind',))
        self.assertEqual((settings.chroma_host, settings.chroma_mode), ('127.0.0.1', 'http'))
        self.assertEqual((settings.retrieval_profile, settings.answer_provider, settings.embedding_provider,
                          settings.reranker_provider), ('hybrid', 'bedrock', 'bedrock', 'bedrock'))
        self.assertEqual(settings.bedrock_api_key, 'fixture-bedrock-key-value')
        reader = (output / 'reader.env').read_text()
        admin = (output / 'host-admin.env').read_text()
        self.assertNotIn('ADMIN_CLIENT_SECRET', reader)
        self.assertIn('ADMIN_CLIENT_SECRET', admin)
        self.assertNotIn('FLOW_SIGNING_KEY', admin)
        self.assertNotIn('BOOTSTRAP', reader + admin)
        for secret in (settings.identity_browser_client_secret, settings.bedrock_api_key):
            self.assertNotIn(secret, json.dumps(report))
            self.assertNotIn(secret, (output / 'reader.toml').read_text() + (output / 'compose.env').read_text())
        self.assertNotIn(settings.neo4j_password, (output / 'compose.env').read_text())

    def test_local_mode_needs_no_domain_or_email_and_stays_on_this_computer(self):
        output = self.root / 'local'
        prepare(self.profile, output)
        settings = self.load(output)
        self.assertEqual(settings.public_base_url, 'http://localhost:8000')
        self.assertEqual(settings.identity_issuer_url, 'http://localhost:8001/realms/graphmind')
        self.assertFalse(settings.browser_cookie_secure)
        compose = (output / 'compose.env').read_text()
        self.assertIn('GRAPHMIND_BIND_IP="127.0.0.1"', compose)
        self.assertIn('COMPOSE_PROFILES="redis"', compose)
        self.assertTrue((output / 'models').is_dir() and (output / 'imports').is_dir())

    def test_a_quick_setup_needs_one_choice_and_keeps_the_key_out_of_the_launcher(self):
        output = self.root / 'quick'
        with patch('tools.docker_configuration.os.getgid', create=True,
                   return_value=self.profile['secret_gid']):
            prepare(quick_profile('bedrock', str(self.root / 'bedrock-key')), output)
            with self.assertRaises(ValueError):
                prepare(quick_profile('nvidia'), self.root / 'missing-key')
        settings = self.load(output)
        self.assertEqual((settings.public_base_url, settings.answer_provider), ('http://localhost:8000', 'bedrock'))
        launcher = (output / 'gm').read_bytes()
        self.assertTrue(launcher.startswith(b'#!/bin/sh\n'))
        self.assertIn(b'run --rm --no-deps admin', launcher)
        self.assertNotIn(b'fixture-bedrock-key-value', launcher)
        with self.assertRaises(ValueError):
            quick_profile('ollama', key_file='a-key')

    def test_public_mode_uses_https_secure_cookies_and_the_given_names(self):
        output = self.root / 'public'
        prepare(self.public, output)
        settings = self.load(output)
        self.assertEqual(settings.public_base_url, 'https://rag.example.com')
        self.assertTrue(settings.browser_cookie_secure)
        compose = (output / 'compose.env').read_text()
        for line in ('GRAPHMIND_BIND_IP="0.0.0.0"', 'GRAPHMIND_PORT_A="80"', 'GRAPHMIND_PORT_B="443"'):
            self.assertIn(line, compose)

    def test_nvidia_models_keep_their_key_private_and_stay_under_the_request_limit(self):
        (self.root / 'nvidia-key').write_text('fixture-nvidia-key-value\n')
        output = self.root / 'nvidia'
        profile = {**self.profile, 'models': 'nvidia', 'bedrock_key_file': None}
        with self.assertRaises(ValueError):
            prepare(profile, output)
        report = prepare({**profile, 'nvidia_key_file': str(self.root / 'nvidia-key')}, output)
        settings = self.load(output)
        self.assertEqual((settings.answer_provider, settings.embedding_provider, settings.openai_api_key),
                         ('openai', 'openai', 'fixture-nvidia-key-value'))
        self.assertEqual(settings.reranker_provider, 'nvidia')
        self.assertTrue(0 < settings.openai_requests_per_minute <= 30)
        shown = json.dumps(report) + (output / 'reader.toml').read_text() + (output / 'compose.env').read_text()
        self.assertNotIn('fixture-nvidia-key-value', shown)

    def test_questions_wait_their_turn_and_hosted_models_answer_several_at_once(self):
        prepare(self.profile, self.root / 'hosted')
        hosted = self.load(self.root / 'hosted')
        self.assertEqual((hosted.max_concurrent_queries, hosted.query_queue_timeout_seconds), (4, 30.0))
        prepare({**self.custom(), 'models': 'ollama', 'answers': None, 'search': None}, self.root / 'local')
        # One graphics card answers one question at a time; the others wait rather than fail.
        local = self.load(self.root / 'local')
        self.assertEqual((local.max_concurrent_queries, local.query_queue_timeout_seconds), (1, 30.0))

    def test_reading_facts_has_its_own_model_and_private_key(self):
        (self.root / 'facts-key').write_text('fixture-facts-key-value\n')
        facts = {'base_url': 'https://models.example.test/v1', 'model': 'maker/reader-1',
                 'key_file': str(self.root / 'facts-key'), 'requests_per_minute': 20}
        output = self.root / 'facts'
        report = prepare({**self.profile, 'facts': facts}, output)
        settings = self.load(output)
        self.assertEqual((settings.facts_model, settings.facts_api_key, settings.facts_requests_per_minute),
                         ('maker/reader-1', 'fixture-facts-key-value', 20))
        shown = json.dumps(report) + (output / 'reader.toml').read_text() + (output / 'compose.env').read_text()
        self.assertNotIn('fixture-facts-key-value', shown)
        for wrong in ({}, {**facts, 'extra': 1}, {**facts, 'model': 'two words'}, 'yes'):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                prepare({**self.profile, 'facts': wrong}, self.root / 'wrong-facts')
        prepare(self.profile, self.root / 'no-facts')
        self.assertEqual(self.load(self.root / 'no-facts').facts_api_key, '')

    def test_checking_answers_can_have_its_own_model_or_be_left_out(self):
        (self.root / 'check-key').write_text('fixture-check-key-value\n')
        checks = {'base_url': 'https://models.example.test/v1', 'model': 'maker/checker-1',
                  'key_file': str(self.root / 'check-key'), 'requests_per_minute': 20}
        output = self.root / 'checks'
        report = prepare({**self.profile, 'checks': checks}, output)
        settings = self.load(output)
        self.assertEqual((settings.answer_check, settings.check_base_url, settings.check_model, settings.check_api_key,
                          settings.check_requests_per_minute),
                         (True, 'https://models.example.test/v1', 'maker/checker-1', 'fixture-check-key-value', 20))
        shown = json.dumps(report) + (output / 'reader.toml').read_text() + (output / 'compose.env').read_text()
        self.assertNotIn('fixture-check-key-value', shown)
        for wrong in ({}, True, 'ollama', {**checks, 'extra': 1}, {**checks, 'model': 'two words'},
                      {**checks, 'base_url': 'http://models.example.test/v1'}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                prepare({**self.profile, 'checks': wrong}, self.root / 'wrong-checks')
        prepare({**self.profile, 'checks': False}, self.root / 'no-checks')
        self.assertFalse(self.load(self.root / 'no-checks').answer_check)
        prepare(self.profile, self.root / 'usual-checks')
        usual = self.load(self.root / 'usual-checks')
        self.assertEqual((usual.answer_check, usual.check_model), (True, ''))

    def custom(self, **values):
        (self.root / 'model-key').write_text('fixture-model-key-value\n')
        (self.root / 'other-key').write_text('fixture-other-key-value\n')
        return {**{key: value for key, value in self.profile.items() if not key.startswith('bedrock')},
                'models': 'custom', 'search': {'model': 'maker/search-1', 'dimension': 1536},
                'answers': {'base_url': 'https://models.example.test/v1', 'model': 'maker/chat-1',
                            'key_file': str(self.root / 'model-key')}, **values}

    def test_any_compatible_service_can_answer_and_search(self):
        prepare(self.custom(), self.root / 'one')
        settings = self.load(self.root / 'one')
        self.assertEqual((settings.answer_provider, settings.openai_base_url, settings.answer_model,
                          settings.openai_api_key), ('openai', 'https://models.example.test/v1', 'maker/chat-1',
                                                     'fixture-model-key-value'))
        self.assertEqual((settings.embedding_provider, settings.embedding_model, settings.embedding_dimension,
                          settings.embedding_api_key, settings.reranker_provider),
                         ('openai', 'maker/search-1', 1536, '', 'none'))
        self.assertEqual(settings.facts_api_key, '')
        other = {'base_url': 'https://other.example.test/v1', 'key_file': str(self.root / 'other-key')}
        prepare(self.custom(search={'model': 's', 'dimension': 256, **other}, ranking={'model': 'r', **other}),
                self.root / 'three')
        settings = self.load(self.root / 'three')
        self.assertEqual((settings.embedding_base_url, settings.embedding_api_key, settings.reranker_provider,
                          settings.reranker_base_url, settings.reranker_api_key, settings.reranker_model),
                         ('https://other.example.test/v1', 'fixture-other-key-value', 'cohere',
                          'https://other.example.test/v1', 'fixture-other-key-value', 'r'))
        for name in ('reader.toml', 'compose.env', 'gm', 'preparation.json'):
            self.assertNotIn('-key-value', (self.root / 'three' / name).read_text())

    def test_a_service_without_search_is_joined_by_a_model_on_this_computer(self):
        prepare(self.custom(search='ollama'), self.root / 'mixed')
        settings = self.load(self.root / 'mixed')
        self.assertEqual((settings.answer_provider, settings.embedding_provider, settings.embedding_dimension),
                         ('openai', 'ollama', 1024))
        self.assertIn('COMPOSE_PROFILES="redis,ollama"', (self.root / 'mixed/compose.env').read_text())
        launcher = (self.root / 'mixed/gm').read_text()
        self.assertIn('for model in bge-m3;', launcher)

    def test_a_wrong_service_is_refused_before_anything_is_written(self):
        good = self.custom()
        for number, wrong in enumerate((
                {'answers': None}, {'search': None}, {'search': 'elsewhere'}, {'answers': {**good['answers'], 'extra': 1}},
                {'answers': {**good['answers'], 'base_url': 'http://models.example.test/v1'}},
                {'answers': {**good['answers'], 'base_url': 'https://a@models.example.test'}},
                {'answers': {**good['answers'], 'model': 'two words'}},
                {'answers': {**good['answers'], 'requests_per_minute': True}},
                {'search': {'model': 's', 'dimension': '1536'}}, {'search': {'model': 's', 'dimension': 8}},
                {'search': {'model': 's', 'dimension': 256, 'base_url': 'https://other.example.test'}},
                {'ranking': {'model': 'r'}}, {'models': 'nvidia'}, {'gpu': True}, {'gpu': 'yes'})):
            output = self.root / f'wrong-{number}'
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                prepare({**good, **wrong}, output)
            self.assertFalse(output.exists())

    def test_the_answering_model_can_read_facts_when_named_again(self):
        answers = {**self.custom()['answers'], 'requests_per_minute': 25}
        facts = {key: answers[key] for key in ('base_url', 'model', 'key_file')}
        prepare(self.custom(answers=answers, facts=facts), self.root / 'facts')
        settings = self.load(self.root / 'facts')
        self.assertEqual((settings.facts_base_url, settings.facts_model, settings.facts_api_key),
                         (settings.openai_base_url, settings.answer_model, settings.openai_api_key))
        # Nothing is taken from the answers' limit behind the developer's back.
        self.assertEqual((settings.openai_requests_per_minute, settings.facts_requests_per_minute), (25, 0))
        # The old shortcut is gone: facts are always described in full.
        for profile in (self.custom(facts=True), {**self.profile, 'facts': True}):
            with self.subTest(models=profile['models']), self.assertRaises(ValueError):
                prepare(profile, self.root / 'shortcut')
        prepare({**self.custom(), 'models': 'ollama', 'answers': None, 'search': None, 'facts': 'ollama'},
                self.root / 'local-facts')
        self.assertEqual(self.load(self.root / 'local-facts').facts_provider, 'ollama')
        with self.assertRaises(ValueError):
            prepare({**self.custom(), 'facts': 'ollama'}, self.root / 'hosted-ollama-facts')

    def test_quick_setup_names_the_fact_model_in_full(self):
        nvidia = quick_profile('nvidia', key_file='/keys/nvidia', facts=True, facts_limit=10)
        self.assertEqual(nvidia['facts'], {'base_url': 'https://integrate.api.nvidia.com/v1',
                                           'model': MODELS['nvidia']['answer_model'],
                                           'key_file': '/keys/nvidia', 'requests_per_minute': 10})
        custom = quick_profile('custom', key_file='/keys/k', base_url='https://models.example.test/v1',
                               answer_model='maker/chat-1', facts=True)
        self.assertEqual(custom['facts'], {'base_url': 'https://models.example.test/v1', 'model': 'maker/chat-1',
                                           'key_file': '/keys/k'})
        self.assertEqual(quick_profile('ollama', facts=True)['facts'], 'ollama')
        for models in ('bedrock', 'diagnostic'):
            with self.subTest(models=models), self.assertRaises(ValueError):
                quick_profile(models, key_file='/keys/x' if models == 'bedrock' else None, facts=True)

    def test_models_on_this_computer_are_downloaded_into_a_private_folder(self):
        with patch('tools.docker_configuration.os.getgid', create=True, return_value=1000), \
                patch('tools.docker_configuration.secret_group', return_value=self.profile['secret_gid']):
            prepare(quick_profile('ollama', answer_model='llama3.2:1b', gpu=True), self.root / 'here')
        self.assertTrue((self.root / 'here/models/ollama').is_dir())
        launcher = (self.root / 'here/gm').read_text()
        self.assertIn('for model in bge-m3 llama3.2:1b;', launcher)
        self.assertIn((self.root / 'here/models/ollama').as_posix(), launcher)
        image = yaml.safe_load((DEPLOY / 'compose.yaml').read_text())['services']['ollama']['image']
        self.assertIn(OLLAMA_IMAGE, image)
        self.assertIn(OLLAMA_IMAGE, launcher)
        self.assertNotIn('download-models ]', render(self.profile, self.root / 'x')['gm'].decode())

    def test_the_graphics_card_is_used_only_when_asked_for(self):
        local = {**self.custom(), 'models': 'ollama', 'answers': None, 'search': None}
        self.assertNotIn(b'compose.gpu', render(local, self.root / 'x')['gm'])
        for windows, name in ((True, b'compose.gpu-wsl.yaml'), (False, b'compose.gpu.yaml')):
            with patch('tools.docker_configuration.Path.exists', return_value=windows):
                self.assertIn(name, render({**local, 'gpu': True}, self.root / 'x')['gm'])
            compose = yaml.safe_load((DEPLOY / name.decode()).read_text())
            self.assertEqual(list(compose['services']), ['ollama'])

    def test_quick_setup_of_any_service(self):
        key = str(self.root / 'model-key')
        profile = quick_profile('custom', key, base_url='https://models.example.test/v1', answer_model='m',
                                search_model='s', dimension=768, facts=True)
        self.assertEqual((profile['answers']['key_file'], profile['search'], profile['facts']),
                         (key, {'model': 's', 'dimension': 768},
                          {'base_url': 'https://models.example.test/v1', 'model': 'm', 'key_file': key}))
        self.assertEqual(quick_profile('custom', key, base_url='https://x.test', answer_model='m')['search'], 'ollama')
        for values in ({'base_url': 'https://x.test'}, {'base_url': 'https://x.test', 'answer_model': 'm',
                                                        'search_model': 's'}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                quick_profile('custom', key, **values)
        with self.assertRaises(ValueError):
            quick_profile('nvidia', key, base_url='https://x.test')

    def test_private_models_select_the_model_server_and_reranking_the_larger_image(self):
        (self.root / 'weights' / 'ollama').mkdir(parents=True)
        private = {**self.profile, 'models': 'ollama', 'bedrock_key_file': None,
                   'models_dir': str(self.root / 'weights')}
        for name, extra, reranker, image in (('private-models', {}, 'none', 'hosted'),
                                             ('reranking', {'local_reranker': True}, 'local', 'local')):
            if extra:
                with self.assertRaises(ValueError):  # Its weights must be there first.
                    prepare({**private, **extra}, self.root / 'missing')
                (self.root / 'weights' / 'reranker').mkdir()
            output = self.root / name
            prepare({**private, **extra}, output)
            settings = self.load(output)
            self.assertEqual((settings.answer_mode, settings.reranker_provider, settings.bedrock_api_key),
                             ('local', reranker, ''))
            compose = (output / 'compose.env').read_text()
            self.assertIn('COMPOSE_PROFILES="redis,ollama"', compose)
            self.assertIn(f'GRAPHMIND_REQUIREMENTS="{image}"', compose)
        with self.assertRaises(ValueError):
            prepare({**self.profile, 'local_reranker': True}, self.root / 'hosted-reranking')
        output = self.root / 'no-models'
        prepare({**self.profile, 'models': 'diagnostic', 'bedrock_key_file': None}, output)
        self.assertEqual(self.load(output).answer_provider, 'extractive')

    def test_canonical_realm_preserves_pkce_verification_and_scoped_service_account(self):
        files = render(self.public, self.root / 'new')
        realm = json.loads(files['realm-import.json'])
        self.assertTrue(realm['verifyEmail'])
        self.assertFalse(realm['registrationAllowed'])
        self.assertEqual(len(realm['users']), 1)
        self.assertNotIn('credentials', realm['users'][0])
        self.assertEqual(realm['users'][0]['clientRoles']['realm-management'],
                         ['query-users', 'view-users', 'manage-users',
                          'query-clients', 'view-clients', 'manage-clients'])
        self.assertFalse(any(client.get('directAccessGrantsEnabled') for client in realm['clients']))
        client = next(client for client in realm['clients'] if client['clientId'] == 'graphmind-web')
        self.assertEqual(client['attributes']['pkce.code.challenge.method'], 'S256')
        self.assertEqual(client['redirectUris'], ['https://rag.example.com/auth/callback'])
        self.assertFalse(realm['identityProviders'][0]['enabled'])
        # A developer kit: the developer's app signs up its own users, and an administrator
        # creates and resets GraphMind accounts. Nothing here sends email.
        self.assertFalse(realm['resetPasswordAllowed'])
        self.assertNotIn('smtpServer', realm)
        self.assertFalse(self.load_rendered(files).signup_enabled)
        for key, value in (('signup', True), ('signup', False), ('smtp_file', str(self.root / 'smtp.json'))):
            with self.subTest(key=key), self.assertRaises(ValueError):
                render({**self.public, key: value}, self.root / 'new')

    def load_rendered(self, files):
        output = self.root / 'rendered'
        output.mkdir(exist_ok=True)
        for name in ('reader.toml', 'reader.env'):
            (output / name).write_bytes(files[name])
        return self.load(output)

    def test_renderer_does_not_treat_private_values_as_json_source(self):
        result = render_realm('{"value":"${VALUE}"}', {'VALUE': 'quote" and \\ slash'})
        self.assertEqual(result['value'], 'quote" and \\ slash')

    def test_backup_restore_and_upgrade_are_one_command_each(self):
        launcher = render(self.profile, self.root / 'x')['gm'].decode()
        operations = (DEPLOY / 'operations.sh').as_posix()
        self.assertIn('backup|restore|upgrade) exec sh ' + operations + ' "$0" "$@"', launcher)
        script = (DEPLOY / 'operations.sh').read_text()
        self.assertTrue(script.startswith('#!/bin/sh') and 'set -eu' in script)
        # Every store is copied, the downloaded models are not, and the archive is private.
        for volume in ('app_data', 'chroma_data', 'neo4j_data', 'postgres_data', 'keycloak_data', 'caddy_data'):
            self.assertIn(volume, script)
        self.assertNotIn('ollama_home', script)
        self.assertIn('--exclude=./models', script)
        self.assertIn('chmod 600', script)
        self.assertIn('umask 077', script)
        # Backups are the developer's to keep or remove; nothing here deletes one.
        self.assertNotIn('rm -f', script)
        self.assertNotIn('GM_KEEP_BACKUPS', script)
        # A restore asks first, and refuses another installation's backup.
        self.assertIn('Type yes', script)
        self.assertIn('belongs to another installation', script)
        # Restored settings stay readable by the containers' private group, as setup left them.
        self.assertIn('-xpf "$work/settings.tar"', script)
        self.assertIn('chgrp "$GRAPHMIND_SECRET_GID"', script)
        # An upgrade that does not start puts the old images and data back.
        self.assertIn('before-upgrade', script)
        self.assertIn('restore "$saved" --yes', script)
        self.assertIn(b'eol=lf', (DEPLOY / '.gitattributes').read_bytes())

    def test_retry_preserves_existing_secrets(self):
        output = self.root / 'new'
        prepare(self.profile, output)
        before = (output / 'reader.env').read_bytes()
        with self.assertRaises(FileExistsError):
            prepare(self.profile, output)
        self.assertEqual((output / 'reader.env').read_bytes(), before)

    def test_unsafe_or_incomplete_profiles_fail_before_output_creation(self):
        (self.root / 'bad-key').write_text('key with spaces\nand lines')
        (self.root / 'empty').mkdir()
        for key, value in (('reader_host', 'rag.example.com/path'), ('identity_host', 'rag.example.com'),
                           ('acme_email', ''), ('secret_gid', 0), ('project_name', 'other'), ('answer_model', 'name\nmalformed'),
                           ('mode', 'other'), ('models', 'other'), ('schema_version', 1),
                           ('bedrock_key_file', None), ('bedrock_key_file', str(self.root / 'bad-key')),
                           ('imports_dir', str(self.root)), ('unknown', 1)):
            profile = {**self.public, key: value}
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                prepare(profile, self.root / 'rejected')
            self.assertFalse((self.root / 'rejected').exists())
        with self.assertRaises(ValueError):  # Retained weights are required, never downloaded.
            prepare({**self.profile, 'models': 'ollama', 'models_dir': str(self.root / 'empty')}, self.root / 'rejected')
        with self.assertRaises(ValueError):
            prepare(self.profile, self.root / '$PRIVATE')

    def test_google_is_enabled_only_from_explicit_private_configuration(self):
        path = self.root / 'google.json'
        path.write_text(json.dumps({'clientId': 'test-client', 'clientSecret': 'test-secret'}))
        files = render({**self.public, 'google_file': str(path)}, self.root / 'new')
        provider = json.loads(files['realm-import.json'])['identityProviders'][0]
        self.assertTrue(provider['enabled'])
        self.assertEqual(provider['config']['clientId'], 'test-client')
        self.assertNotIn(b'test-secret', files['reader.env'] + files['compose.env'])

    def test_redis_is_private_to_the_installation_and_keeps_nothing_on_disk(self):
        output = self.root / 'new-private'
        prepare(self.profile, output)
        settings = self.load(output)
        conf = dict(line.split(' ', 1) for line in (output / 'redis.conf').read_text().splitlines())
        self.assertEqual(conf['requirepass'], settings.redis_password)
        self.assertGreaterEqual(len(settings.redis_password), 32)
        self.assertEqual((conf['bind'], conf['save'], conf['appendonly']), ('127.0.0.1', '""', 'no'))
        self.assertIn('maxmemory', conf)
        self.assertIn('REDIS_PASSWORD', (output / 'host-admin.env').read_text())  # A host deletion clears it too.
        for name in ('compose.env', 'reader.toml', 'gm', 'preparation.json'):
            self.assertNotIn(settings.redis_password, (output / name).read_text())
        service = yaml.safe_load((DEPLOY / 'compose.yaml').read_text())['services']['redis']
        self.assertEqual((service['network_mode'], service['secrets']), ('service:gateway', ['redis_conf']))
        self.assertNotIn('volumes', service)

    def test_charts_are_optional_and_stay_on_this_computer(self):
        def launcher(profile):
            return render(profile, self.root / 'x')
        self.assertNotIn(b'monitoring', launcher(self.profile)['gm'])
        self.assertNotIn('grafana-password', launcher(self.profile))
        files = launcher({**self.public, 'monitoring': True})
        self.assertIn(b'compose.monitoring.yaml', files['gm'])
        self.assertNotIn(files['grafana-password'], files['gm'] + files['compose.env'] + files['reader.toml'])
        self.assertTrue(quick_profile('diagnostic', monitoring=True)['monitoring'])
        with self.assertRaises(ValueError):
            launcher({**self.profile, 'monitoring': 'yes'})
        services = yaml.safe_load((DEPLOY / 'compose.monitoring.yaml').read_text())['services']
        published = [port for service in services.values() for port in service.get('ports', [])]
        self.assertEqual(published, ['127.0.0.1:${GRAPHMIND_GRAFANA_PORT:-3000}:3000'])
        self.assertIn('--web.listen-address=127.0.0.1:9090', services['prometheus']['command'])
        self.assertEqual(services['grafana']['environment']['GF_AUTH_ANONYMOUS_ENABLED'], 'false')
        # Prometheus reads the port the reader really uses.
        port = tomllib.loads(files['reader.toml'].decode())['graphmind']['metrics_port']
        self.assertIn(f'127.0.0.1:{port}', (DEPLOY / 'monitoring/prometheus.yml').read_text())


class DockerTopologyTests(unittest.TestCase):
    def test_every_chart_shows_a_figure_that_exists(self):
        from graphmind.metrics import Metrics
        known = {family.name for family in Metrics().registry.collect()} | {'graphmind_documents'}
        dashboard = json.loads((DEPLOY / 'monitoring/graphmind.json').read_text())
        for panel in dashboard['panels']:
            for target in panel['targets']:
                for name in re.findall(r'graphmind_[a-z_]+', target['expr']):
                    with self.subTest(panel=panel['title'], name=name):
                        self.assertIn(re.sub(r'_(total|bucket)$', '', name), known)

    def test_loopback_boundary_persistence_and_secret_access_are_preserved(self):
        compose = yaml.safe_load((DEPLOY / 'compose.yaml').read_text())
        services = compose['services']
        self.assertEqual([name for name, service in services.items() if service.get('ports')], ['gateway'])
        for name, service in services.items():
            with self.subTest(service=name):
                self.assertFalse(service.get('privileged', False))
                if name != 'gateway':
                    self.assertEqual(service['network_mode'], 'service:gateway')
                    for unsupported in ('extra_hosts', 'hostname', 'dns', 'dns_search', 'ports', 'expose', 'networks'):
                        self.assertNotIn(unsupported, service)
                self.assertTrue(all(not isinstance(volume, list) for volume in service.get('volumes', [])))
        self.assertEqual(services['reader']['secrets'], ['reader_env'])
        self.assertEqual(services['worker']['secrets'], ['reader_env'])
        self.assertEqual(services['admin']['secrets'], ['host_admin_env'])
        for role in ('reader', 'worker', 'admin'):
            self.assertIn('app_data:/var/lib/graphmind', services[role]['volumes'])
            models = next(volume for volume in services[role]['volumes'] if isinstance(volume, dict) and volume['target'] == '/models')
            self.assertTrue(models['read_only'])
        self.assertEqual(services['proxy']['depends_on']['identity-setup']['condition'], 'service_completed_successfully')
        self.assertEqual(services['admin']['profiles'], ['tools'])
        self.assertEqual(len(services['gateway']['extra_hosts']), 2)

    def test_each_image_is_built_by_one_service_only(self):
        # Two builds of one image can differ, and an admin command would then
        # recreate part of a running installation.
        services = yaml.safe_load((DEPLOY / 'compose.yaml').read_text())['services']
        built = [service['image'] for service in services.values() if 'build' in service]
        self.assertEqual(len(built), len(set(built)))

    def test_startup_graph_has_no_cycle_and_no_backend_port_is_published(self):
        services = yaml.safe_load((DEPLOY / 'compose.yaml').read_text())['services']
        def visit(name, stack):
            self.assertNotIn(name, stack, 'Startup cycle')
            dependencies = set(services[name].get('depends_on', {}))
            if services[name].get('network_mode', '').startswith('service:'):
                dependencies.add(services[name]['network_mode'].split(':', 1)[1])
            for dependency in dependencies:
                self.assertIn(dependency, services)
                visit(dependency, {*stack, name})
        for name in services:
            visit(name, set())
        ports = services['gateway']['ports']
        # Two gateway ports only; local mode binds them to this computer.
        self.assertEqual(len(ports), 2)
        self.assertTrue(all(port.startswith('${GRAPHMIND_BIND_IP:?}:') for port in ports))

    def test_container_commands_reuse_cli_and_reject_reader_command_injection(self):
        launcher = module('runtime')
        reader = launcher.command(['reader'])
        self.assertIn('graphmind.cli', reader)
        self.assertEqual(reader[-5:], ['serve', '--host', '127.0.0.1', '--port', '18000'])
        self.assertIn('/run/secrets/reader_env', launcher.command(['worker']))
        admin = launcher.command(['admin', 'accounts', 'list'])
        self.assertIn('/run/secrets/host_admin_env', admin)
        self.assertEqual(admin[-2:], ['accounts', 'list'])
        for values in ([], ['reader', 'accounts', 'delete'], ['unknown']):
            with self.subTest(values=values), self.assertRaises(ValueError):
                launcher.command(values)


class DockerBuildTests(unittest.TestCase):
    def test_every_image_dependency_is_pinned_with_a_hash(self):
        for name in ('hosted', 'local'):
            text = (DEPLOY / f'requirements-{name}.txt').read_text()
            packages = [line for line in text.splitlines() if line and not line.startswith((' ', '#', '--'))]
            self.assertGreater(len(packages), 80)
            for line in packages:
                with self.subTest(name=name, line=line):
                    self.assertTrue(line.endswith(' \\') and '==' in line)
            self.assertNotIn('litellm', text)
            self.assertNotIn('nvidia', text)
        self.assertIn('torch==', (DEPLOY / 'requirements-local.txt').read_text())
        self.assertNotIn('torch==', (DEPLOY / 'requirements-hosted.txt').read_text())
        self.assertIn('--require-hashes', (DEPLOY / 'Dockerfile').read_text())

    def test_the_build_context_is_an_allow_list_without_private_files(self):
        lines = [line for line in (DEPLOY / 'Dockerfile.dockerignore').read_text().splitlines()
                 if line and not line.startswith('#')]
        self.assertEqual(lines[0], '*')
        allowed = [line[1:] for line in lines if line.startswith('!')]
        for private in ('.env', 'docs', '.git', '.claude', 'legacy', 'tests'):
            self.assertNotIn(private, allowed)
        self.assertIn('**/.env', lines)


class FakeIdentity:
    def __init__(self):
        self.realm = {'realm': 'graphmind', 'attributes': {'retained': 'value'}, 'eventsListeners': ['jboss-logging']}
        self.profile = {}
        self.flows = []
        self.executions = []
        self.configs = {}
        self.bad_profile = False

    def request(self, method, path, payload=None):
        api = module('bootstrap_identity')
        if path == api.REALM:
            if method == 'PUT': self.realm.update(copy.deepcopy(payload))
            return copy.deepcopy(self.realm)
        if path.endswith('/users/profile'):
            if method == 'PUT': self.profile = copy.deepcopy(payload)
            result = copy.deepcopy(self.profile)
            if self.bad_profile:
                result['attributes'][-1]['permissions']['edit'] = ['admin', 'user']
            return result
        if path.endswith('/authentication/flows'):
            if method == 'POST': self.flows.append(copy.deepcopy(payload))
            return copy.deepcopy(self.flows)
        if path.endswith('/executions/execution'):
            self.executions.append({'id': str(len(self.executions)), 'providerId': payload['provider']})
            return None
        if '/authentication/executions/' in path and path.endswith('/config'):
            identifier = path.split('/')[-2]
            self.configs[identifier] = copy.deepcopy(payload)
            next(row for row in self.executions if row['id'] == identifier)['authenticationConfig'] = identifier
            return None
        if '/authentication/config/' in path:
            return copy.deepcopy(self.configs[path.split('/')[-1]])
        if path.endswith('/executions'):
            if method == 'PUT':
                next(row for row in self.executions if row['id'] == payload['id']).update(payload)
            return copy.deepcopy(self.executions)
        raise AssertionError('Unexpected identity endpoint')


class DockerIdentityBootstrapTests(unittest.TestCase):
    def test_bootstrap_activates_canonical_policy_idempotently_and_preserves_existing_state(self):
        api = FakeIdentity()
        profile = json.loads((REPOSITORY / 'deploy/keycloak/graphmind-user-profile.json').read_text())
        policy = json.loads((DEPLOY / 'identity-policy.json').read_text())
        bootstrap = module('bootstrap_identity')
        for _ in range(2):
            result = bootstrap.activate(api, profile, policy)
            self.assertTrue(result['configured'])
        # No password recovery by email; a changed password still ends every session.
        self.assertEqual((api.flows, api.executions), ([], []))
        self.assertIs(api.realm['resetPasswordAllowed'], False)
        self.assertEqual(api.realm['attributes']['retained'], 'value')
        self.assertEqual(api.realm['eventsListeners'], ['jboss-logging', 'graphmind-password-revocation'])

    def test_failed_profile_readback_does_not_activate_recovery_or_expose_reader(self):
        api = FakeIdentity()
        api.bad_profile = True
        profile = json.loads((REPOSITORY / 'deploy/keycloak/graphmind-user-profile.json').read_text())
        policy = json.loads((DEPLOY / 'identity-policy.json').read_text())
        with self.assertRaises(ValueError): module('bootstrap_identity').activate(api, profile, policy)
        self.assertNotIn('graphmind-password-revocation', api.realm.get('eventsListeners') or [])

    def test_bootstrap_transport_refuses_redirects_and_other_realms(self):
        bootstrap = module('bootstrap_identity')
        self.assertIsNone(bootstrap.NoRedirects().redirect_request(None, None, 302, '', {}, 'https://elsewhere.example'))
        api = object.__new__(bootstrap.AdminAPI)
        with self.assertRaises(ValueError): api.request('GET', 'admin/realms/master')
