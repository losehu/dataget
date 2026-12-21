from unittest import TestCase,mock
from pathlib import Path
from tempfile import TemporaryDirectory
from deploy import app_channel as a

class Launch(TestCase):
    def exercise(self,active,results):
        with TemporaryDirectory() as tmp, mock.patch.object(a,'REQUEST',Path(tmp)/'request'), \
             mock.patch.object(a,'controller_running',return_value=active), \
             mock.patch.object(a,'call',return_value='type AP'), \
             mock.patch.object(a,'connected',side_effect=results), \
             mock.patch.object(a,'restart') as restart:
            selected=[]
            restart.side_effect=lambda:selected.append(a.REQUEST.exists())
            result=a.refresh()
            self.assertFalse(a.REQUEST.exists())
            return result,selected

    def test_active(self):
        self.assertEqual(self.exercise(True,[]),(2,[]))

    def test_start(self):
        self.assertEqual(self.exercise(False,[True]),(0,[True]))

    def test_fallback(self):
        self.assertEqual(self.exercise(False,[False,True]),(0,[True,False]))
        self.assertEqual(self.exercise(False,[False,False]),(1,[True,False]))
