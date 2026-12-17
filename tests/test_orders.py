import tempfile
import unittest
from pathlib import Path
from orders import Store, PACKAGES, quantity_from

class OrdersTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=str(Path(self.tmp.name)/"orders.db")
        self.s=Store(self.path,database_url="")
        self.s.init()
    def tearDown(self):
        self.tmp.cleanup()
    def order(self, oid="A"*16, method="transfer", quantity=2, user=12):
        return self.s.create(oid,user,user,"Test","nat_35",quantity,method,"test detail")
    def test_quantity(self):
        for invalid in ["²","0","-1","101","1.5","",None,"a","9"*5000]:
            self.assertIsNone(quantity_from(invalid))
        self.assertEqual(quantity_from("٧"),7)
        self.assertEqual(quantity_from("100"),100)
    def test_price_and_duplicate(self):
        self.assertTrue(self.order())
        self.assertFalse(self.order())
        self.assertEqual(self.s.get("A"*16)["total"],70000)
        self.assertEqual(len(self.s.recent()),1)
    def test_reopen_and_owner(self):
        self.order()
        self.order("B"*16,user=13)
        reopened=Store(self.path,database_url="")
        self.assertEqual(len(reopened.recent(12)),1)
        self.assertEqual(len(reopened.recent(13)),1)
        self.assertEqual(reopened.get("A"*16)["status"],"pending")
    def test_invalid_package_and_qty(self):
        for pkg,qty in [("bad",2),("nat_35",0),("nat_35",101)]:
            with self.assertRaises(ValueError):
                self.s.create("C"*16,1,1,"Test",pkg,qty,"cash","address")
    def test_decision_atomic(self):
        self.order()
        self.assertTrue(self.s.decision("A"*16,"approved",123))
        self.assertFalse(self.s.decision("A"*16,"rejected",123))
        self.assertEqual(self.s.get("A"*16)["status"],"approved")
    def test_rejected_cannot_deliver(self):
        self.order()
        self.s.decision("A"*16,"rejected",123)
        self.assertEqual(self.s.reserve_delivery("A"*16,123)[0],"state")
        self.assertFalse(self.s.finish_delivery("A"*16,123))
    def test_stock_unique_and_insufficient(self):
        self.order()
        self.s.decision("A"*16,"approved",123)
        self.assertEqual(self.s.add_stock("nat_35",["CODE1","CODE1"]),1)
        self.assertEqual(self.s.reserve_delivery("A"*16,123),("stock",[]))
        self.assertEqual(self.s.get("A"*16)["status"],"approved")
        self.assertEqual(self.s.inventory()["nat_35"],1)
    def test_delivery_reserves_once(self):
        self.order()
        self.order("B"*16)
        self.s.decision("A"*16,"approved",123)
        self.s.decision("B"*16,"approved",123)
        self.s.add_stock("nat_35",["ONE","TWO"])
        status,codes=self.s.reserve_delivery("A"*16,123)
        self.assertEqual(status,"ok")
        self.assertEqual(set(codes),{"ONE","TWO"})
        self.assertEqual(self.s.reserve_delivery("A"*16,123)[0],"state")
        self.assertEqual(self.s.reserve_delivery("B"*16,123)[0],"stock")
        self.assertTrue(self.s.finish_delivery("A"*16,123,88))
        self.assertFalse(self.s.finish_delivery("A"*16,123,88))
        self.assertEqual(self.s.sales()[0]["total"],70000)
    def test_cash_requires_approval(self):
        self.order(method="cash")
        self.assertFalse(self.s.finish_delivery("A"*16,123,cash=True))
        self.s.decision("A"*16,"approved",123)
        self.assertEqual(self.s.reserve_delivery("A"*16,123)[0],"state")
        self.assertTrue(self.s.finish_delivery("A"*16,123,cash=True))
        self.assertEqual(self.s.sales()[0]["payment"],"cash")
    def test_uncertain_send_keeps_codes(self):
        self.order(quantity=1)
        self.s.decision("A"*16,"approved",123)
        self.s.add_stock("nat_35",["CODE1"])
        self.s.reserve_delivery("A"*16,123)
        self.assertEqual(self.s.get("A"*16)["status"],"sending")
        self.assertFalse(self.s.inventory())
        self.assertEqual(self.s.get("A"*16)["delivery_codes"],"CODE1")

if __name__=="__main__": unittest.main()
