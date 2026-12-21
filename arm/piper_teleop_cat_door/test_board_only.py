import threading
import unittest
from unittest.mock import patch,Mock
from types import SimpleNamespace as NS
import remote_recorder as r


class Independent(unittest.TestCase):
    def test_start_finish_no_samples(self):
        for discard in [False,True]:
            started=threading.Event()
            link=NS(clock=NS(offset=0.,local=float),healthy=lambda:True,
                    last_status={'acquisition':{'local_record_v1':True}})
            messages=[]
            def send(m):
                messages.append(m)
                if m['type']=='START':
                    started.set()
                else:
                    link.last_status['acquisition']['record']=dict(request=m['request'],
                        frames=5,started=0.,done=True)
            ctrl=NS(history=[dict(t=1.)],lock=threading.Lock(),request_stop=Mock())
            cams=NS(capture_snapshot=lambda:{},send_record=send,errors={})
            with patch.object(r,'get_link',return_value=link),patch.object(r,'require_storage'), \
                    patch.object(r,'require_usb3'),patch.object(r.RemoteEpisode,'_complete'):
                ep=r.RemoteEpisode(dict(record_on_nvidia=True),'test',cams,ctrl)
                self.assertTrue(started.wait(2))
                for i in range(1200):
                    ep.append_raw(dict(t=i))
                self.assertTrue(ep.raw.empty())
                (ep.discard if discard else ep.finish)()
                self.assertTrue(ep.done.wait(2))
                self.assertEqual([m['type'] for m in messages],['START','DISCARD' if discard else 'FINISH'])
                self.assertNotIn('history',messages[0])
                self.assertTrue(messages[0]['local_record_v1'])
                ctrl.request_stop.assert_not_called()
