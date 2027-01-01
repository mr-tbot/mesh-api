"""Network-free integration tests for the synchronous Chat Completions loop."""

import copy
import json
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

# Support discovery by absolute path from outside the proposed directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import web_tools
from web_tools import WebTools, WebToolsConfig


BASELINE = {
    'model': 'test-model',
    'messages': [
        {'role': 'system', 'content': 'Answer briefly.'},
        {'role': 'user', 'content': 'What is happening? 🌦'},
    ],
    'max_tokens': 1000,
}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Transport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.posts = []

    def __call__(self, payload, *, timeout):
        self.posts.append((copy.deepcopy(payload), timeout))
        response = next(self.responses)
        return response() if callable(response) else response


def answer(content=None, *, calls=None, usage=None, finish_reason='stop'):
    message = {'role': 'assistant', 'content': content}
    if calls is not None:
        message['tool_calls'] = calls
    body = {'choices': [{'message': message, 'finish_reason': finish_reason}]}
    if usage is not None:
        body['usage'] = usage
    return 200, body


def call(call_id, query='Colorado news', *, args=None, name='web_search'):
    return {'id': call_id, 'type': 'function', 'function': {
        'name': name, 'arguments': json.dumps({'query': query}) if args is None else args,
    }}


class _FakeResponse:
    """Stands in for the MESH-API response wrapper: parsed body plus raw text."""

    def __init__(self, parsed, text):
        self.parsed = parsed
        self.text = text


class ResponseShapeTests(unittest.TestCase):
    """The loop reads the sender's response wrapper, and never indexes raw text.

    MESH-API keeps both forms of a reply because the sender prints the raw text
    and the loop needs the decoded body. A body that is not JSON must read as "no
    message": the plain sender has always treated that as a failed request, and a
    loop that subscripted a str would turn a provider hiccup into an exception on
    the radio path.
    """

    def _tools(self):
        return WebTools(WebToolsConfig(enabled=True, max_tool_calls=1),
                        search=lambda q, **kw: [{"title": "t", "href": "https://e.invalid",
                                                 "body": "b"}],
                        sanitize=lambda text: text)

    def test_wrapper_body_is_read(self):
        body = {"choices": [{"message": {"role": "assistant", "content": "wrapped answer"}}]}
        transport = Transport((200, _FakeResponse(body, json.dumps(body))))
        out = self._tools().complete(dict(BASELINE), transport, timeout=5, allow_tools=True,
                                      network="meshtastic", sender_id="!00000001")
        self.assertEqual(out, "wrapped answer")

    def test_non_json_body_is_not_indexed(self):
        transport = Transport((200, _FakeResponse(None, "<html>gateway timed out</html>")))
        out = self._tools().complete(dict(BASELINE), transport, timeout=5, allow_tools=True,
                                      network="meshtastic", sender_id="!00000002")
        self.assertIsNone(out)

    def test_wrapper_rejection_is_recognised(self):
        body = {"error": {"message": "this model does not support tools", "code": "bad_request"}}
        plain = {"choices": [{"message": {"role": "assistant", "content": "no-tools answer"}}]}
        transport = Transport(
            (400, _FakeResponse(body, json.dumps(body))),
            (200, _FakeResponse(plain, json.dumps(plain))),
        )
        out = self._tools().complete(dict(BASELINE), transport, timeout=5, allow_tools=True,
                                      network="meshtastic", sender_id="!00000003")
        self.assertEqual(out, "no-tools answer")
        self.assertNotIn("tools", transport.posts[-1][0])


class WebToolsTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.searches = []

    def search(self, query, **kwargs):
        self.searches.append((query, kwargs))
        return [{'title': 'Colorado', 'href': 'https://example.test/news', 'body': 'News.'}]

    def runner(self, **options):
        return WebTools(WebToolsConfig(enabled=True, **options), search=self.search, clock=self.clock)

    def complete(self, runner, post, **kwargs):
        options = dict(allow_tools=True, network='meshtastic', sender_id='!deadbeef')
        options.update(kwargs)
        return runner.complete(copy.deepcopy(BASELINE), post, timeout=60, **options)

    def test_normal_round_trip(self):
        calls = [call('first')]
        post = Transport(answer(calls=calls), answer('The latest news.', finish_reason='tool_calls'))
        self.assertEqual(self.complete(self.runner(), post), 'The latest news.')
        initial, timeout = post.posts[0]
        self.assertEqual(timeout, 30)
        self.assertEqual(initial['tool_choice'], 'auto')
        self.assertIs(initial['parallel_tool_calls'], False)
        schema, = initial['tools']
        self.assertEqual(schema['type'], 'function')
        self.assertEqual(schema['function']['name'], 'web_search')
        self.assertEqual(schema['function']['parameters']['required'], ['query'])
        self.assertEqual(self.searches, [('Colorado news', {
            'timeout': 30, 'backend': 'duckduckgo', 'region': 'us-en', 'max_results': 5,
        })])
        assistant, result = post.posts[1][0]['messages'][2:]
        self.assertEqual(assistant, {'role': 'assistant', 'content': None, 'tool_calls': calls})
        self.assertEqual((result['role'], result['tool_call_id']), ('tool', 'first'))
        self.assertEqual(json.loads(result['content']), [
            {'title': 'Colorado', 'href': 'https://example.test/news', 'body': 'News.'},
        ])

    def test_no_tools_body_identical_to_baseline(self):
        for runner, opts in [(self.runner(), {'allow_tools': False}),
                             (self.runner(), {'sender_id': None}),
                             (WebTools(), {})]:
            with self.subTest(opts=opts):
                post = Transport(answer('Plain.'))
                self.assertEqual(self.complete(runner, post, **opts), 'Plain.')
                payload, timeout = post.posts[0]
                self.assertEqual(json.dumps(payload).encode(), json.dumps(BASELINE).encode())
                self.assertEqual(timeout, 60)
        self.assertEqual(self.searches, [])

    def test_multi_call_batch(self):
        calls = [call('a'), call('b', 'Second query')]
        post = Transport(answer(calls=calls), answer('Answers.'))
        original = copy.deepcopy(BASELINE)
        result = self.runner().complete(original, post, timeout=60, allow_tools=True,
                                        network='meshcore', sender_id='!mc-test')
        self.assertEqual(result, 'Answers.')
        self.assertEqual(original, BASELINE)
        request = post.posts[1][0]
        self.assertNotIn('tools', request)
        assistant, first, second, note = request['messages'][2:]
        self.assertEqual(assistant['tool_calls'], calls)
        self.assertEqual([(m['role'], m['tool_call_id']) for m in (first, second)],
                         [('tool', 'a'), ('tool', 'b')])
        self.assertIn('budget', note['content'])
        self.assertEqual([q for q, _ in self.searches], ['Colorado news', 'Second query'])

    def test_max_tool_calls_rejects_whole_over_budget_batch(self):
        post = Transport(answer(calls=[call('a'), call('b')]), answer('No search.'))
        self.assertEqual(self.complete(self.runner(max_tool_calls=1), post), 'No search.')
        self.assertEqual(self.searches, [])
        final = post.posts[1][0]
        self.assertNotIn('tools', final)
        self.assertEqual(final['messages'][:-1], BASELINE['messages'])
        self.assertIn('budget', final['messages'][-1]['content'])

    def test_max_tool_rounds_stops_after_one_round(self):
        post = Transport(answer(calls=[call('a')]), answer('Finished.', calls=[call('ignored')]))
        self.assertEqual(self.complete(self.runner(max_tool_rounds=1), post), 'Finished.')
        self.assertEqual(len(self.searches), 1)
        self.assertEqual(len(post.posts), 2)
        self.assertNotIn('tools', post.posts[1][0])

    def test_model_post_cap_cannot_be_overridden(self):
        post = Transport(answer(calls=[call('a')]), answer(calls=[call('b')]),
                         answer('Third.', calls=[call('ignored')]))
        runner = self.runner(max_tool_rounds=8, max_tool_calls=8)
        self.assertEqual(self.complete(runner, post), 'Third.')
        self.assertEqual(len(post.posts), 3)
        self.assertEqual(len(self.searches), 2)
        self.assertNotIn('tools', post.posts[2][0])

    def test_deadline_stops_search_and_post(self):
        def late_response():
            self.clock.now = 30.0
            return answer(calls=[call('late')])

        post = Transport(late_response)
        self.assertIn('time', self.complete(self.runner(), post).lower())
        self.assertEqual(len(post.posts), 1)
        self.assertEqual(self.searches, [])

    def test_deadline_during_batch_never_sends_partial_transcript(self):
        def search(query, **kwargs):
            rows = self.search(query, **kwargs)
            self.clock.now = 1.0
            return rows

        runner = WebTools(WebToolsConfig(enabled=True, deadline_seconds=1),
                          search=search, clock=self.clock)
        post = Transport(answer(calls=[call('a'), call('b')]))
        self.assertTrue(self.complete(runner, post))
        self.assertEqual(len(self.searches), 1)
        self.assertEqual(len(post.posts), 1)

    def test_explicit_provider_rejection_downgrades_once(self):
        unsupported = (400, {'error': {'message': 'This model does not support tool calling.'}})
        for followup, expected in [(answer('Fallback.'), 'Fallback.'), (unsupported, None)]:
            with self.subTest(followup=followup):
                post = Transport(unsupported, followup)
                self.assertEqual(self.complete(self.runner(), post), expected)
                self.assertEqual([p for p, _ in post.posts][1:], [BASELINE])
        self.assertEqual(self.searches, [])

    def test_ambiguous_failure_and_rejection_after_search_never_retry(self):
        explicit = (422, {'error': {'code': 'unsupported_parameter', 'param': 'parallel_tool_calls'}})

        def offline():
            raise TimeoutError('unknown outcome')

        for replies in [(offline,), ((400, {'error': {'message': 'Invalid tools schema'}}),),
                        (answer(calls=[call('a')]), explicit)]:
            with self.subTest(replies=replies):
                post = Transport(*replies)
                self.complete(self.runner(), post)
                self.assertEqual(len(post.posts), len(replies))
        self.assertEqual(len(self.searches), 1)

    def test_malformed_arguments_reject_batch_before_execution(self):
        for args in ['{', {'query': 'dict, not a JSON string'}, ' ' * 2049 + '{"query":"x"}',
                     '{"query":"a","query":"b"}', '{"query":" "}',
                     '{"query":"ok","extra":1}', '{"query":"\\ud800"}']:
            with self.subTest(args=str(args)[:70]):
                post = Transport(answer(calls=[call('valid'), call('bad', args=args)]))
                result = self.complete(self.runner(), post)
                self.assertTrue(result and len(result) < 100)
                self.assertEqual(len(post.posts), 1)
        self.assertEqual(self.searches, [])

    def test_unknown_function_declines_entire_batch(self):
        post = Transport(answer(calls=[call('valid'), call('evil', name='send_message')]))
        self.assertTrue(self.complete(self.runner(), post))
        self.assertEqual(self.searches, [])
        self.assertEqual(len(post.posts), 1)

    def test_incomplete_or_duplicate_batch_is_never_sent_or_executed(self):
        for incomplete in [dict(call('b'), id=None), call('a'), 'not an object', dict(call('b'), type='other')]:
            with self.subTest(incomplete=incomplete):
                post = Transport(answer(calls=[call('a'), incomplete]))
                self.assertTrue(self.complete(self.runner(), post))
                self.assertEqual(len(post.posts), 1)
        self.assertEqual(self.searches, [])

    def test_previously_spent_call_id_cannot_execute_again(self):
        post = Transport(answer(calls=[call('a')]), answer(calls=[call('a', 'Different query')]))
        self.assertTrue(self.complete(self.runner(), post))
        self.assertEqual(len(post.posts), 2)
        self.assertEqual(len(self.searches), 1)

    def test_usage_records_reported_and_estimated_cost_per_request(self):
        post = Transport(answer(calls=[call('a')], usage=dict(prompt_tokens=30, completion_tokens=7,
                                                            total_tokens=42)), answer('Final.'))
        usage = []
        self.assertEqual(self.complete(self.runner(), post, usage=usage), 'Final.')
        self.assertEqual(len(usage), 2)
        first, second = usage
        self.assertEqual((first.prompt_tokens, first.completion_tokens, first.total_tokens), (30, 7, 42))
        self.assertIs(first.provider_reported, True)
        self.assertIs(second.provider_reported, False)
        self.assertGreater(second.prompt_tokens, 0)
        self.assertGreater(second.completion_tokens, 0)
        self.assertEqual(second.total_tokens, second.prompt_tokens + second.completion_tokens)

    def test_rate_limiter_blocks_third_and_refills_per_network_sender(self):
        runner = self.runner(per_sender_per_minute=2, global_per_minute=10)
        post = Transport(*(answer('OK') for _ in range(4)))
        self.assertEqual(self.complete(runner, post), 'OK')
        self.assertEqual(self.complete(runner, post), 'OK')
        self.assertIn('busy', self.complete(runner, post).lower())
        self.assertEqual(len(post.posts), 2)
        self.assertEqual(self.complete(runner, post, network='meshcore'), 'OK')
        self.clock.now = 30
        self.assertEqual(self.complete(runner, post), 'OK')

    def test_global_limit_applies_across_radios_and_senders(self):
        runner = self.runner(per_sender_per_minute=2, global_per_minute=1)
        post = Transport(answer('OK'), answer('Refilled.'))
        self.assertEqual(self.complete(runner, post), 'OK')
        self.assertIn('busy', self.complete(runner, post, network='meshcore', sender_id='other').lower())
        self.assertEqual(len(post.posts), 1)
        self.clock.now = 60
        self.assertEqual(self.complete(runner, post), 'Refilled.')

    def test_missing_ddgs_logs_once_and_degrades_to_text(self):
        runner = WebTools(WebToolsConfig(enabled=True), clock=self.clock)
        with (patch.dict(sys.modules, {'ddgs': None}),
              patch.object(web_tools, '_warned_missing_ddgs', False),
              self.assertLogs('web_tools', 'WARNING') as logs):
            for _ in range(2):
                post = Transport(answer(calls=[call('a')]), answer('Without search.'))
                self.assertEqual(self.complete(runner, post), 'Without search.')
                self.assertNotIn('tools', post.posts[1][0])
                self.assertEqual(post.posts[1][0]['messages'][:-1], BASELINE['messages'])
        self.assertEqual(len(logs.output), 1)
        self.assertIn('pip install ddgs', logs.output[0])

    def test_ddgs_wiring_and_failure_do_not_leak_backend_error(self):
        record = []

        class FakeDDGS:
            def __init__(self, **kwargs):
                record.append(kwargs)

            def text(self, query, **kwargs):
                record.extend([query, kwargs])
                raise RuntimeError('private upstream diagnostics' * 400)

        ddgs = ModuleType('ddgs')
        ddgs.DDGS = FakeDDGS
        engines = ModuleType('ddgs.engines')
        engines.ENGINES = {'text': {'wikipedia': object()}}
        runner = WebTools(WebToolsConfig(enabled=True, backend='wikipedia', region='uk-en'),
                          clock=self.clock)
        post = Transport(answer(calls=[call('q')]), answer('Search failed.'))
        with patch.dict(sys.modules, {'ddgs': ddgs, 'ddgs.engines': engines}):
            self.assertEqual(self.complete(runner, post), 'Search failed.')
        self.assertEqual(record, [{'timeout': 30, 'verify': True}, 'Colorado news', {
            'region': 'uk-en', 'safesearch': 'moderate', 'max_results': 5, 'page': 1,
            'backend': 'wikipedia',
        }])
        content = post.posts[1][0]['messages'][-1]['content']
        self.assertLess(len(content), 100)
        self.assertNotIn('private', content)

    def test_non_single_or_unknown_backend_cannot_fan_out(self):
        for backend in ('auto', 'all', 'duckduckgo,wikipedia'):
            with self.subTest(backend=backend), self.assertRaises(ValueError):
                WebToolsConfig(backend=backend)

        ddgs = ModuleType('ddgs')
        engines = ModuleType('ddgs.engines')
        engines.ENGINES = {'text': {'duckduckgo': object()}}
        with (patch.dict(sys.modules, {'ddgs': ddgs, 'ddgs.engines': engines}),
              patch.object(ddgs, 'DDGS', create=True, side_effect=AssertionError('unknown backend')) as factory,
              self.assertLogs('web_tools', 'WARNING')):
            runner = WebTools(WebToolsConfig(enabled=True, backend='unknown'), clock=self.clock)
            post = Transport(answer(calls=[call('q')]), answer('Without search.'))
            self.assertEqual(self.complete(runner, post), 'Without search.')
            factory.assert_not_called()

    def test_result_character_budget_caps_whole_transcript(self):
        def search(query, **kwargs):
            return [{'title': 't', 'href': 'https://example.test/', 'body': 'x' * 400}] * 10

        config = WebToolsConfig(enabled=True, max_results=1, max_snippet_chars=4, max_result_chars=115)
        runner = WebTools(config, search=search, clock=self.clock)
        post = Transport(answer(calls=[call('a')]), answer(calls=[call('b')]), answer('Done.'))
        self.assertEqual(self.complete(runner, post), 'Done.')
        results = [m['content'] for m in post.posts[-1][0]['messages'] if m['role'] == 'tool']
        self.assertEqual(len(results), 2)
        self.assertLessEqual(sum(map(len, results)), 115)
        self.assertEqual(json.loads(results[0]), [
            {'title': 't', 'href': 'https://example.test/', 'body': 'xxxx'},
        ])
        self.assertIsInstance(json.loads(results[1]), list)


class ProgressNoticeTests(unittest.TestCase):
    """The one "still working" note a searched turn sends, and when it does not.

    A searched turn costs a model call, a search and a second model call. On a
    radio that wait is indistinguishable from a dropped message, so the caller is
    allowed one courtesy line at the moment work becomes certain. Two failure
    shapes matter here: firing on a turn that never searches, which puts noise on
    a shared channel, and firing more than once, which is the same noise doubled.
    """

    def setUp(self):
        self.clock = Clock()
        self.events = []

    def search(self, query, **kwargs):
        self.events.append('search')
        return [{'title': 'Colorado', 'href': 'https://example.test/news', 'body': 'News.'}]

    def progress(self):
        self.events.append('progress')

    def runner(self, **options):
        return WebTools(WebToolsConfig(enabled=True, **options), search=self.search,
                        clock=self.clock)

    def complete(self, runner, post, **kwargs):
        options = dict(allow_tools=True, network='meshtastic', sender_id='!deadbeef',
                       on_progress=self.progress)
        options.update(kwargs)
        return runner.complete(copy.deepcopy(BASELINE), post, timeout=60, **options)

    def test_notice_precedes_the_first_search(self):
        # Order is the point: the note has to land before the sender starts
        # wondering, which means before the search rather than after the answer.
        post = Transport(answer(calls=[call('a')]), answer('Searched answer.'))
        self.assertEqual(self.complete(self.runner(max_tool_calls=1), post),
                         'Searched answer.')
        self.assertEqual(self.events, ['progress', 'search'])

    def test_direct_answer_sends_nothing(self):
        # A model that answers from memory has not started a research task, so a
        # note here would be noise on every ordinary message.
        post = Transport(answer('Known answer.'))
        self.assertEqual(self.complete(self.runner(max_tool_calls=1), post), 'Known answer.')
        self.assertEqual(self.events, [])

    def test_notice_fires_once_across_several_rounds(self):
        post = Transport(answer(calls=[call('a')]), answer(calls=[call('b')]),
                         answer('Done.'))
        self.assertEqual(self.complete(self.runner(max_tool_calls=2, max_tool_rounds=2), post),
                         'Done.')
        self.assertEqual(self.events, ['progress', 'search', 'search'])

    def test_no_notice_when_tools_are_not_requested(self):
        post = Transport(answer('Plain.'))
        out = self.complete(self.runner(max_tool_calls=1), post, allow_tools=False,
                            on_progress=self.progress)
        self.assertEqual(out, 'Plain.')
        self.assertEqual(self.events, [])

    def test_failing_notice_does_not_cost_the_answer(self):
        def broken():
            self.events.append('progress')
            raise RuntimeError('radio went away mid-notice')

        post = Transport(answer(calls=[call('a')]), answer('Still answered.'))
        out = self.complete(self.runner(max_tool_calls=1), post, on_progress=broken)
        self.assertEqual(out, 'Still answered.')
        self.assertEqual(self.events, ['progress', 'search'])

    def test_no_notice_when_a_call_is_rejected_before_running(self):
        # A malformed batch returns before any search runs, so there is no work to
        # announce and the sender gets the failure note instead.
        bad = {'id': 'x', 'type': 'function', 'function': {'name': 'web_search',
                                                           'arguments': 'not json'}}
        post = Transport(answer(calls=[bad]))
        self.complete(self.runner(max_tool_calls=1), post)
        self.assertEqual(self.events, [])