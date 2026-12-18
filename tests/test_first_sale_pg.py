"""Real SQL, disposable loopback PostgreSQL only. No credentials, RMS or Amazon."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import calc_store_targets as calc
import rakuten_price_patch as worker


@unittest.skipUnless(os.environ.get("FIRST_SALE_TEST_PG") == "1", "requires disposable PostgreSQL")
class SaleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port = sock.getsockname()[1]
        data = Path(tmp.name) / "pg"
        def pg(exe, *args):
            subprocess.run([shutil.which(exe), *args],check=True,stdout=subprocess.DEVNULL,timeout=40)
        pg("initdb","-D",data,"-U","fixture","-A","trust","--no-locale","-E","UTF8")
        pg("pg_ctl","-D",data,"-l",str(Path(tmp.name)/"pg.log"),"-w","start","-o",f"-h 127.0.0.1 -p {port}")
        self.addCleanup(pg,"pg_ctl","-D",data,"-w","stop","-m","fast")
        self.connect = lambda: psycopg.connect(host="127.0.0.1",port=port,user="fixture",dbname="postgres",autocommit=True)
        self.db = self.connect()
        self.addCleanup(self.db.close)
        self.q = self.db.execute
        self.q("""
            CREATE TABLE stores(id bigint primary key,store_code text, mall text default 'rakuten', price_modify_enabled bool default true,
                price_rule_type text default 'default',profit_mode text default 'amount',use_amazon_point bool default false,
                fee_rate numeric default 0.12,rounding_unit int default 1,fixed_cost int default 0,max_stock int default 10);
            CREATE TABLE price_rules(id bigint primary key,store_id bigint,enabled bool default true,rule_name text default 'test',
                priority int default 1,min_amazon_price int default 0,max_amazon_price int,profit_rate numeric default 0,
                profit_amount int default 350,fee_rate numeric,fixed_cost int,rounding_unit int,updated_at timestamptz);
            CREATE TABLE store_settings(store_id bigint,order_fulfillment_settings_json jsonb);
            CREATE TABLE store_products(id bigint primary key,store_id bigint,asin text,mall_item_code text,sku_code text,
                current_price int,current_stock int default 4, force_stop bool default false,enabled bool default true,
                no_price_change bool default false,current_status text, target_price int,target_stock int default 2,
                item_name text,updated_at timestamptz);
            CREATE TABLE amazon_products(asin text,amazon_price int,amazon_point int,available_qty int,gift_available bool,
                business_ng bool default false,system_error bool default false,ng_reason text,checked_at timestamptz);
            CREATE TABLE rakuten_orders(id bigint primary key,store_id bigint,asin text,mall_item_code text,sku_code text,
                order_status text default 'imported', raw_order_json jsonb default '{}',normalized_task_json jsonb default '{}',
                quantity int, order_amount int);
            CREATE TABLE asin_fixed_price_settings(store_id bigint,asin text,enabled bool,fixed_price int);
            CREATE TABLE rakuten_price_api_pending_state(store_product_id bigint,pending_since timestamptz);
            INSERT INTO stores(id,store_code) VALUES(1,'rakuten_1'),(2,'rakuten_2');
            INSERT INTO price_rules(id,store_id) VALUES(1,1),(2,2);
            INSERT INTO amazon_products(asin,amazon_price,amazon_point,available_qty) VALUES('A',2000,0,9),('B',2000,0,10);
            INSERT INTO store_products(id,store_id,asin,mall_item_code,sku_code,current_price)
                VALUES(1,1,'A','a','a1',2671),(2,2,'A','a','a1',2671),(3,2,'B','b','b1',2500);
            INSERT INTO rakuten_orders(id,store_id,mall_item_code,sku_code,quantity) VALUES(1,1,'a','a1',1);
            INSERT INTO rakuten_orders(id,store_id,mall_item_code,sku_code,quantity,raw_order_json)
                VALUES(2,2,'a','a1',1,'{"order":{"orderProgress":900}}');
        """)
        self.sql = (ROOT/"docs/migrations/20261218_first_sale_pricing.sql").read_text(encoding="utf-8")
        self.q(self.sql)
        self.q(self.sql)

    def prices(self):
        return [calc.calc_target_for_row(r) for r in calc.fetch_calc_targets(self.db)]

    def test_lifecycle(self):
        q = self.q
        self.assertEqual([t['target_price'] for t in self.prices()],[2671]*3)
        q("UPDATE stores SET first_sale_enabled=true,first_sale_limit=id")
        q("UPDATE price_rules SET first_profit_amount=100")
        old = self.prices()
        self.assertEqual([t['target_price'] for t in old],[2671,2387,2387])
        calc.update_target_batch(self.db, old)
        q("UPDATE store_products SET current_price=target_price, target_stock=2 WHERE id=2")
        q("""INSERT INTO rakuten_orders(id,store_id,mall_item_code,sku_code,quantity,order_amount,normalized_task_json)
             VALUES (3,2,'a','a1',2,4774,'{"amazon_purchase_cap":{"break_even_amazon_total":4200}}')""")
        self.assertEqual(q("SELECT units FROM rakuten_sold_units WHERE store_id=2").fetchone(),(2,))
        self.assertEqual(calc.reprice_sales(self.db,'rakuten_2'),1)
        calc.update_target_batch(self.db,old)
        self.assertEqual(q("SELECT target_price, target_stock FROM store_products WHERE id=2").fetchone(),(2671,2))
        q("INSERT INTO rakuten_price_api_pending_state VALUES(3,'2020-01-01')")
        with patch.object(worker,'connect_db',self.connect):
            rows = worker.fetch_price_targets('rakuten_2',1,pending_queue=True)
            self.assertEqual(rows[0]['store_product_id'],2)
        q("UPDATE store_products SET current_price=target_price WHERE id=2")
        self.assertIsNone(q("SELECT first_sale_live_profit FROM store_products WHERE id=2").fetchone()[0])
        q("""UPDATE rakuten_orders SET normalized_task_json='{"amazon_purchase_cap":{"desired_profit_total":700}}' WHERE id=3""")
        self.assertEqual(q("SELECT normalized_task_json#>>'{amazon_purchase_cap,desired_profit_total}' FROM rakuten_orders WHERE id=3").fetchone(),('200',))
        self.assertEqual(calc.reprice_sales(self.db,'rakuten_2'),0)
        q("""UPDATE rakuten_orders SET raw_order_json='{"order":{"orderProgress":900}}' WHERE id=3""")
        self.assertEqual(calc.reprice_sales(self.db,'rakuten_2'),1)
        self.assertEqual(q("SELECT target_price FROM store_products WHERE id=2").fetchone(),(2387,))
        q("UPDATE price_rules SET first_profit_amount=NULL WHERE store_id=2")
        self.assertEqual(self.prices()[1]['target_price'],2671)
        q("UPDATE price_rules SET first_profit_amount=0 WHERE store_id=2")
        self.assertEqual(self.prices()[1]['target_price'],2273)
        q("""INSERT INTO store_settings VALUES (2,'{"rakuten_target_price_floor":2450}')""")
        self.assertEqual(self.prices()[1]['target_price'],2450)
        q("INSERT INTO asin_fixed_price_settings VALUES(2,'A',true,3000)")
        self.assertEqual(self.prices()[1]['target_price'],3000)
        self.assertIsNone(self.prices()[1]['first_sale_target_profit'])
        # Two separate units, duplicate sync, and cancellation of one line.
        q("UPDATE price_rules SET first_profit_amount=100 WHERE store_id=2")
        q("INSERT INTO rakuten_orders(id,store_id,mall_item_code,sku_code,quantity) VALUES (4,2,'b','b1',1)")
        q("UPDATE rakuten_orders SET quantity=1,order_status='imported' WHERE id=4")
        self.assertEqual(self.prices()[2]['first_sale_target_profit'],100)
        q("INSERT INTO rakuten_orders(id,store_id,mall_item_code,sku_code,quantity) VALUES (5,2,'b','b1',1)")
        self.assertIsNone(self.prices()[2]['first_sale_target_profit'])
        q("UPDATE rakuten_orders SET order_status='cancelled' WHERE id=4")
        self.assertEqual(self.prices()[2]['first_sale_target_profit'],100)


if __name__ == "__main__":
    unittest.main()
