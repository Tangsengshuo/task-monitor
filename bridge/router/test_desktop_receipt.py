"""Synthetic regression tests for desktop_receipt (no real chat or desktop access)."""
import json
import tempfile
import unittest
from pathlib import Path

import desktop_receipt as dr

TASK = '优化 isort 输出并重跑测试'
ANSWER = '已完成：结果如下'


def jsonl(record):
    return (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8')


def user(prompt=TASK, *, content=None, source='USER_EXPLICIT', status='DONE'):
    text = content if content is not None else '<USER_REQUEST>\n' + prompt + '\n</USER_REQUEST>'
    return {'type': 'USER_INPUT', 'source': source, 'status': status,
            'content': text, 'created_at': '2026-01-01T00:00:00Z'}


def response(answer=ANSWER, *, model='agy-model', status='DONE',
             source='MODEL', tool_calls=None, **extra):
    record = {'type': 'PLANNER_RESPONSE', 'source': source, 'status': status,
              'content': answer, 'model': model,
              'tool_calls': [] if tool_calls is None else tool_calls,
              'created_at': '2026-01-01T00:00:01Z'}
    record.update(extra)
    return record


class DesktopReceiptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = (Path(self._tmp.name) / 'brain' / 'chat-id'
                     / '.system_generated' / 'logs' / 'transcript_full.jsonl')
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'')

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def append(self, *records):
        with self.path.open('ab') as handle:
            for record in records:
                handle.write(jsonl(record))

    def append_raw(self, data):
        with self.path.open('ab') as handle:
            handle.write(data)

    def poll(self, baseline, prompt=TASK):
        return dr.poll(self.path, baseline, prompt)

    # ------------------------------------------------------------------
    # happy path / state machine
    # ------------------------------------------------------------------
    def test_waits_then_returns_the_final_done_response(self):
        baseline = dr.cursor(self.path)
        self.append(user())
        self.assertIsNone(self.poll(baseline))

        self.append(response('工具中间答复', tool_calls=[{'name': 'read_file'}]))
        self.assertIsNone(self.poll(baseline))

        self.append({'type': 'GENERIC', 'status': 'DONE', 'content': 'tool output'})
        self.assertIsNone(self.poll(baseline))

        self.append(response(ANSWER))
        self.assertEqual(self.poll(baseline), {'answer': ANSWER, 'model': 'agy-model'})
        self.assertEqual(self.poll(baseline), {'answer': ANSWER, 'model': 'agy-model'})

    def test_history_is_never_attributed(self):
        self.append(user('旧任务'), response('旧回答'))
        baseline = dr.cursor(self.path)
        self.assertIsNone(self.poll(baseline))

        self.append(response('迟到的旧回答'))
        self.assertIsNone(self.poll(baseline))

        self.append(user(), response('本次回答'))
        self.assertEqual(self.poll(baseline), {'answer': '本次回答', 'model': 'agy-model'})

    def test_thinking_is_not_returned(self):
        baseline = dr.cursor(self.path)
        self.append(user(), response('公开回答', thinking='PRIVATE-CHAIN'))
        result = self.poll(baseline)
        self.assertEqual(result, {'answer': '公开回答', 'model': 'agy-model'})
        self.assertNotIn('PRIVATE-CHAIN', json.dumps(result, ensure_ascii=False))

    def test_non_done_and_foreign_source_responses_are_ignored(self):
        baseline = dr.cursor(self.path)
        self.append(user())
        self.append(response('未完成', status='RUNNING'))
        self.append(response('工具来源', source='TOOL'))
        self.append(response('', status='DONE'))
        self.assertIsNone(self.poll(baseline))
        self.append(response('最终答复'))
        self.assertEqual(self.poll(baseline)['answer'], '最终答复')

    def test_answer_is_returned_verbatim(self):
        answer = '第一行 结果\n第二行 with `code`\n'
        baseline = dr.cursor(self.path)
        self.append(user(), response(answer))
        result = self.poll(baseline)
        self.assertEqual(result['answer'], answer)

    def test_later_planner_step_means_the_turn_is_not_final(self):
        baseline = dr.cursor(self.path)
        # A text-only response followed by another planner step is not the answer.
        self.append(user(), response('中间文本'),
                    response('', tool_calls=[{'name': 'read_file'}]))
        self.assertIsNone(self.poll(baseline))
        self.append(response('最终答复'))
        self.assertEqual(self.poll(baseline), {'answer': '最终答复', 'model': 'agy-model'})

    def test_trailing_tool_activity_keeps_the_final_answer(self):
        baseline = dr.cursor(self.path)
        self.append(user(), response('答复'), {'type': 'GENERIC', 'status': 'DONE',
                                              'content': 'tool activity log'})
        self.assertEqual(self.poll(baseline)['answer'], '答复')

    def test_user_turn_after_the_answer_is_irrelevant(self):
        baseline = dr.cursor(self.path)
        self.append(user(), response('第一轮答复'), user('下一轮任务'))
        self.assertEqual(self.poll(baseline)['answer'], '第一轮答复')

    # ------------------------------------------------------------------
    # explicit failures
    # ------------------------------------------------------------------
    def test_wrong_first_task_raises(self):
        baseline = dr.cursor(self.path)
        self.append(user('另一个任务'), response())
        with self.assertRaises(ValueError) as caught:
            self.poll(baseline)
        self.assertIn('exact task', str(caught.exception))

    def test_unwrapped_user_input_raises(self):
        baseline = dr.cursor(self.path)
        self.append(user(content='任务原文'))
        with self.assertRaises(ValueError):
            self.poll(baseline)

    def test_second_user_turn_before_reply_raises(self):
        baseline = dr.cursor(self.path)
        self.append(user(), user(), response())
        with self.assertRaises(ValueError) as caught:
            self.poll(baseline)
        self.assertIn('another user turn', str(caught.exception))

    def test_truncated_log_raises(self):
        self.append(user('旧任务'), response('旧回答'))
        baseline = dr.cursor(self.path)
        self.path.write_bytes(b'')
        with self.assertRaises(ValueError) as caught:
            self.poll(baseline)
        self.assertIn('truncated', str(caught.exception))

    def test_replaced_log_raises(self):
        self.append({'type': 'GENERIC', 'content': 'X' * 200})
        baseline = dr.cursor(self.path)
        self.path.write_bytes(jsonl({'type': 'GENERIC', 'content': 'Y' * 200}))
        with self.assertRaises(ValueError) as caught:
            self.poll(baseline)
        self.assertIn('replaced', str(caught.exception))

    def test_deleted_log_raises(self):
        self.append(user(), response('旧回答'))
        baseline = dr.cursor(self.path)
        self.path.unlink()
        with self.assertRaises(ValueError) as caught:
            self.poll(baseline)
        self.assertIn('disappeared', str(caught.exception))

    def test_malformed_record_raises(self):
        baseline = dr.cursor(self.path)
        self.append_raw(b'not a json line\n')
        with self.assertRaises(ValueError) as caught:
            self.poll(baseline)
        self.assertIn('valid JSON', str(caught.exception))

    def test_non_object_record_raises(self):
        baseline = dr.cursor(self.path)
        self.append_raw(b'[1, 2]\n')
        with self.assertRaises(ValueError) as caught:
            self.poll(baseline)
        self.assertIn('JSON object', str(caught.exception))

    def test_invalid_baseline_raises(self):
        with self.assertRaises(ValueError) as caught:
            dr.poll(self.path, {}, TASK)
        self.assertIn('baseline', str(caught.exception))

    # ------------------------------------------------------------------
    # framing: split lines, CRLF, leading newlines, mid-line baselines
    # ------------------------------------------------------------------
    def test_split_lines_and_crlf_and_split_utf8(self):
        baseline = dr.cursor(self.path)
        task_line = json.dumps(user(), ensure_ascii=False).encode('utf-8') + b'\r\n'
        self.append_raw(task_line[:12])
        self.assertIsNone(self.poll(baseline))
        self.append_raw(task_line[12:])
        self.assertIsNone(self.poll(baseline))

        final_line = (json.dumps(response('结果 已完成'), ensure_ascii=False)
                      .encode('utf-8') + b'\r\n')
        cut = final_line.find('结'.encode('utf-8')) + 1     # inside a UTF-8 character
        self.append_raw(final_line[:cut])
        self.assertIsNone(self.poll(baseline))
        self.append_raw(final_line[cut:])
        self.assertEqual(self.poll(baseline)['answer'], '结果 已完成')

    def test_leading_blank_lines_are_ignored(self):
        baseline = dr.cursor(self.path)
        self.append_raw(b'\r\n\r\n\n')
        self.append(user())
        self.assertIsNone(self.poll(baseline))
        self.append(response('答案'))
        self.assertEqual(self.poll(baseline)['answer'], '答案')

    def test_baseline_inside_a_line_skips_that_remainder(self):
        self.path.write_bytes(b'{"type":"GENERIC","content":"pre-baseline"}')  # no newline
        baseline = dr.cursor(self.path)
        self.append_raw(b'\n')
        self.append(user(), response('答案'))
        self.assertEqual(self.poll(baseline)['answer'], '答案')

    def test_complete_record_without_newline_is_accepted(self):
        baseline = dr.cursor(self.path)
        self.append(user())
        self.append_raw(json.dumps(response('无换行答复'), ensure_ascii=False).encode('utf-8'))
        self.assertEqual(self.poll(baseline)['answer'], '无换行答复')

    def test_metadata_suffix_keeps_the_task_exact(self):
        content = ('<USER_REQUEST>\n' + TASK + '\n</USER_REQUEST>'
                   '\n<ADDITIONAL_METADATA>{"chat":"id"}</ADDITIONAL_METADATA>')
        baseline = dr.cursor(self.path)
        self.append(user(content=content), response('元数据答复'))
        self.assertEqual(self.poll(baseline)['answer'], '元数据答复')

    def test_metadata_cannot_smuggle_another_task(self):
        content = ('<USER_REQUEST>\n另一个任务\n</USER_REQUEST>'
                   '\n<ADDITIONAL_METADATA>{"chat":"id"}</ADDITIONAL_METADATA>')
        baseline = dr.cursor(self.path)
        self.append(user(content=content))
        with self.assertRaises(ValueError):
            self.poll(baseline)

    def test_crlf_wrapped_prompt_matches(self):
        baseline = dr.cursor(self.path)
        self.append(user(content='<USER_REQUEST>\r\n' + TASK + '\r\n</USER_REQUEST>'))
        self.append(response('CRLF 答复'))
        self.assertEqual(self.poll(baseline)['answer'], 'CRLF 答复')

    # ------------------------------------------------------------------
    # transcript creation
    # ------------------------------------------------------------------
    def test_missing_transcript_before_dispatch_is_waited_for(self):
        path = Path(self._tmp.name) / 'later' / 'transcript_full.jsonl'
        baseline = dr.cursor(path)
        self.assertIsNone(dr.poll(path, baseline, TASK))
        path.parent.mkdir(parents=True)
        path.write_bytes(jsonl(user()) + jsonl(response('稍后创建')))
        self.assertEqual(dr.poll(path, baseline, TASK)['answer'], '稍后创建')

    def test_empty_transcript_returns_nothing(self):
        baseline = dr.cursor(self.path)
        self.assertIsNone(self.poll(baseline))


if __name__ == '__main__':
    unittest.main()
