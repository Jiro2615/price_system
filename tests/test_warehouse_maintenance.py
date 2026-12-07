"""Test RMS visibility vs. price/stock eligibility without contacting RMS."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rakuten_store_catalog_sync as catalog
import rakuten_price_patch as prices
import rakuten_inventory_bulk_upsert as stock
import rakuten_inventory_reconcile as reconciliation
import import_rakuten_normal_item_csv as csv_import
from db_config import connect_db


def catalog_item(key):
    return {"manageNumber": key, "hideItem": True, "variants": {key: {"standardPrice": "300"}}}


class VisibilityTests(unittest.TestCase):
    def test_hidden_is_not_a_stop_and_payloads_never_publish(self):
        rows, _ = catalog.catalog_rows([catalog_item("sku")], "")
        self.assertEqual((rows[0]["status"], rows[0]["enabled"]), ("warehouse", True))
        target = {"mall_item_code": "sku", "sku_code": "sku", "target_price": 310, "target_stock": 4}
        self.assertEqual(prices.build_price_patch_payload(target), {"variants": {"sku": {"standardPrice": "310"}}})
        self.assertEqual(stock.build_inventory_row(target), {"manageNumber": "sku", "variantId": "sku", "mode": "ABSOLUTE", "quantity": 4})


@unittest.skipUnless(os.getenv("WAREHOUSE_TEMP_DB") == "1", "opt in for session-local PostgreSQL fixtures")
class WarehouseDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect_db(connect_timeout=7, options="-c search_path=pg_temp,pg_catalog -c statement_timeout=7000")
        self.addCleanup(self.conn.close)
        self.q = self.conn.cursor()
        # Use only temporary tables even though apply_rows commits internally.
        self.q.execute("""
            CREATE TEMP TABLE stores (id int, store_code text, mall text, max_stock int);
            CREATE TEMP TABLE amazon_products (asin text primary key, created_at timestamp, updated_at timestamp,
                amazon_price int, amazon_point int, available_qty int, business_ng boolean, system_error boolean,
                ng_reason text, checked_at timestamp);
            CREATE TEMP TABLE store_products (id serial primary key,store_id int,asin text,mall_item_code text,
                sku_code text,current_price int,current_stock int,target_price int,target_stock int,current_status text,
                enabled boolean,force_stop boolean,no_price_change boolean default false,item_name text,rakuten_image_url text,
                rakuten_image_path text,rakuten_image_type text,rakuten_genre_id bigint,stock_zero_since timestamptz,
                api_last_synced_at timestamp,api_last_error text,created_at timestamp,updated_at timestamp,
                rms_inventory_checked_at timestamp,rms_inventory_last_error text,rakuten_csv_update_blocked boolean default false);
            INSERT INTO stores VALUES(1,'rakuten_1','rakuten',10),(2,'rakuten_2','rakuten',10);
        """)
        for store in (1, 2):
            self.q.executemany("""INSERT INTO store_products(store_id,mall_item_code,sku_code,enabled,force_stop,current_status)
                VALUES(%s,%s,%s,%s,%s,%s)""", [(store,k,k,on,stop,status) for k,on,stop,status in (
                ("active",True,False,"synced"),("manual",False,False,"warehouse"),("force",False,True,"warehouse"),
                ("del",False,True,"rms_deleted"),("pending",True,False,"delete_pending"),("stop-on",True,True,"warehouse"))])

    def exercise(self, replace):
        keys=("active","manual","force","del","pending","stop-on","new")
        for store in ("rakuten_1","rakuten_2"):
            rows,_=catalog.catalog_rows([catalog_item(k) for k in keys],"")
            catalog.apply_rows(self.conn,store,rows,replace_store_products=replace,asin_map={k:k for k in keys})
            self.q.execute("""SELECT mall_item_code,enabled,force_stop,current_status FROM store_products p JOIN stores s
                ON p.store_id=s.id WHERE s.store_code=%s""",(store,))
            states={k:(on,stop,status) for k,on,stop,status in self.q}
            self.assertEqual(states,{"active":(True,False,"warehouse"),"new":(True,False,"warehouse"),
                "manual":(False,False,"warehouse"),"force":(False,True,"warehouse"),
                "del":(False,True,"rms_deleted"),"pending":(True,False,"delete_pending"),"stop-on":(True,True,"warehouse")})
            self.q.execute("UPDATE store_products SET target_price=310,target_stock=4")
            # The normal readers own/close connections; keep our temporary session open.
            class Borrow:
                def cursor(inner): return self.conn.cursor()
                def close(inner): pass
            with patch.object(prices,"connect_db",return_value=Borrow()),patch.object(stock,"connect_db",return_value=Borrow()):
                p=prices.fetch_price_targets(store,0)
                inv=stock.fetch_inventory_targets(store,0)
            self.assertEqual({r["sku_code"] for r in p},{"active","new"})
            self.assertEqual({r["sku_code"] for r in inv},{"active","new"})
            for r in p:
                prices.update_success(self.q,r,310)
                stock.update_success(self.q,r)
                reconciliation.save_success(self.q,r["store_product_id"],4)
                self.q.execute("SELECT current_status,current_price,current_stock FROM store_products WHERE id=%s",(r["store_product_id"],))
                self.assertEqual(self.q.fetchone(),("warehouse",310,4))

    def test_normal_sync(self):
        self.exercise(False)

    def test_rebuild_keeps_protected_rows(self):
        self.exercise(True)

    def test_partial_csv_does_not_remove_warehouse_or_clear_stops(self):
        self.q.execute("UPDATE store_products SET api_last_error='operator hold' WHERE NOT enabled OR force_stop")
        def apply(key, flag):
            csv_import.upsert_store_product(self.conn,1,{"manage_number":key,"sku_code":key,"warehouse":flag})
            self.q.execute("SELECT current_status,enabled FROM store_products WHERE store_id=1 AND mall_item_code=%s",(key,))
            return self.q.fetchone()
        self.assertEqual(apply("active","1"),("warehouse",True))
        self.assertEqual(apply("active",""),("warehouse",True))
        self.assertEqual(apply("active","0"),("synced",True))
        self.assertEqual(apply("del","1"),("rms_deleted",False))
        self.assertEqual(apply("manual","0"),("warehouse",False))
        self.assertEqual(apply("stop-on","0"),("warehouse",True))
        self.q.execute("""SELECT count(*) FROM store_products WHERE (NOT enabled OR force_stop)
                          AND api_last_error IS DISTINCT FROM 'operator hold'""")
        self.assertEqual(self.q.fetchone(),(0,))
