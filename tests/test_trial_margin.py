import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from price_trial import DAY, margin


class ProfitRules(unittest.TestCase):
    def value(self, days, sales=(), events=(), first=False, **rules):
        config = dict(floor=100, ceiling=600, initial=200, normal=350, up=50, count=3,
                      window=7, burst=100, wait=7, drop=50, long_wait=14, long_drop=50)
        config.update(rules)
        return margin(dict(start=0,now=days*DAY,rule=config,initial=first,
                           sales=[(d*DAY,n) for d,n in sales],events=[(d*DAY,x) for d,x in events]))

    def test_decay_only_in_stock_and_thresholds_once(self):
        self.assertEqual(self.value(6.9),350)
        self.assertEqual(self.value(7),300)
        self.assertEqual(self.value(29),250)
        self.assertEqual(self.value(14,events=[(1,False),(9,True)]),350)
        self.assertEqual(self.value(20,events=[(8,False)]),300)
        self.assertEqual(self.value(20,events=[(0,False),(10,True),(15,False)]),350)

    def test_burst_replay_reset_and_bounds(self):
        self.assertEqual(self.value(6,[(1,1),(2,1),(5,1)],first=True),400)
        self.assertEqual(self.value(13,[(1,2),(9,1)]),450)
        self.assertEqual(self.value(20,[(12,1)]),300)
        self.assertEqual(self.value(6,[(1,12)]),600)
        self.assertEqual(self.value(14,first=True,drop=500),100)
        self.assertEqual(self.value(7,first=True,wait=3,long_wait=7),100)
        self.assertEqual(self.value(7,[(6,1)],first=True,wait=3,long_wait=7),200)
