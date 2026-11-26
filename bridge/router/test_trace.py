"""Prove that a nested outgoing task belongs to one native user turn."""
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch
import zstandard

import routes


class TraceTests(unittest.TestCase):
    def test_resumed_dsh_chat_uses_only_current_unfinished_native_tool_call(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, DSH_HOME=temp, AGENT_BRIDGE_BINDINGS_DIR=temp):
            sid=str(uuid.uuid4())
            log=Path(temp)/'sessions'/'qa'/sid/'session.v3.jsonl.zstd'
            log.parent.mkdir(parents=True)
            def event(seq, kind, **data):return dict(seq=seq,type=kind,data=data)
            def started(seq):return event(seq,'user/message',source={'kind':'user'})
            def called(seq, arg):
                return event(seq,'assistant/message',message={'content':[dict(type='tool-call',id='a',name='agent_bridge_codex_agent',arguments=arg)]})
            events=[started(3),called(4,{'task':'same'}),event(5,'turn/end'),event(6,'turn/start'),started(7)]
            def write():
                with log.open('wb') as f:
                    f.write(zstandard.ZstdCompressor().compress('\n'.join(json.dumps(e) for e in events).encode()))
            write()
            self.assertEqual(routes.dsh_parent_card(sid,'Codex','same'),'')
            events.append(called(9,json.dumps({'task':'same'})));write()
            ticket=str(uuid.uuid4())
            routes.trace_delivery(ticket,'DSH',sid,'Codex','same')
            with routes.transaction() as db:
                parent=db.execute('select parent_key from delivery_trace where id=?',(ticket,)).fetchone()[0]
            self.assertEqual(parent,'DSH/'+sid+'/7')
            events.append(event(10,'tool/result',message={'content':[dict(type='tool-result',toolCallId='a')]}));write()
            self.assertEqual(routes.dsh_parent_card(sid,'Codex','same'),'')

    def test_only_correct_destination_inherits_delivery_id(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, AGENT_BRIDGE_BINDINGS_DIR=temp):
            first,good,wrong=[str(uuid.uuid4()) for _ in range(3)]
            routes.trace_delivery(first,'Codex','a','Gemini','one')
            with patch.dict(os.environ, AGENT_BRIDGE_PARENT_DELIVERY=first):
                routes.trace_delivery(good,'Gemini','b','DSH','two')
                routes.trace_delivery(wrong,'Codex','another','Gemini','three')
            with routes.transaction() as db:
                rows=dict(db.execute('select id,parent_key from delivery_trace'))
            self.assertEqual(rows[good],'delivery/'+first)
            self.assertEqual(rows[wrong],'')
