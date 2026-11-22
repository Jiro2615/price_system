"""Synthetic HTTP responses only; no live Cabinet or product writes."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests
from scripts.listing import cabinet_retry as retry, cabinet_rotation as rotation, rakuten_image_client as image
from tests.test_cabinet_rotation import folder_list_xml


def response(code=200, text='', headers=None):
    return SimpleNamespace(status_code=code,text=text,headers=headers or {},close=Mock())


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('requests.sessions.Session.request',side_effect=AssertionError('Live HTTP forbidden')))
        self.stack.enter_context(patch('psycopg.connect',side_effect=AssertionError('Live DB forbidden')))
        self.sleep=self.stack.enter_context(patch.object(retry.time,'sleep'))
        self.log=io.StringIO()
        self.stack.enter_context(redirect_stdout(self.log))

    def test_503_twice_then_success_and_light_logs(self):
        get=Mock(side_effect=[response(503,'secret response body'),response(503),response()])
        self.assertEqual(retry.cabinet_request_with_retry(get,name='folder list').status_code,200)
        self.assertEqual(get.call_count,3)
        self.assertEqual([x.args[0] for x in self.sleep.call_args_list],[2,5])
        self.assertNotIn('secret',self.log.getvalue())
        self.assertEqual(len(self.log.getvalue().splitlines()),2)

    def test_exhaustion_is_four_attempts_not_an_infinite_retry(self):
        get=Mock(side_effect=lambda:response(503))
        self.assertEqual(retry.cabinet_request_with_retry(get,name='folder list').status_code,503)
        self.assertEqual(get.call_count,4)
        self.assertEqual([x.args[0] for x in self.sleep.call_args_list],[2,5,10])

    def test_transient_statuses_and_network_errors_recover(self):
        for first in [response(x) for x in retry.TRANSIENT_HTTP]+[requests.Timeout('secret'),requests.ConnectionError('secret')]:
            with self.subTest(first=type(first).__name__):
                get=Mock(side_effect=[first,response()])
                self.assertEqual(retry.cabinet_request_with_retry(get,name='read').status_code,200)
                self.assertEqual(get.call_count,2)

    def test_permanent_http_and_certificate_errors_do_not_retry(self):
        for code in (400,401,403,404,409,422):
            get=Mock(return_value=response(code))
            self.assertEqual(retry.cabinet_request_with_retry(get,name='read').status_code,code)
            get.assert_called_once()
        get=Mock(side_effect=requests.exceptions.SSLError('bad certificate'))
        with self.assertRaises(requests.exceptions.SSLError):
            retry.cabinet_request_with_retry(get,name='read')
        get.assert_called_once();self.sleep.assert_not_called()

    def test_retry_after_is_respected_and_long_cooldown_stops(self):
        get=Mock(side_effect=[response(429,headers={'Retry-After':'12'}),response()])
        retry.cabinet_request_with_retry(get,name='read')
        self.sleep.assert_called_once_with(12)
        self.sleep.reset_mock()
        get=Mock(return_value=response(503,headers={'Retry-After':'120'}))
        self.assertEqual(retry.cabinet_request_with_retry(get,name='read').status_code,503)
        get.assert_called_once();self.sleep.assert_not_called()

    def test_timeout_exhaustion_is_a_cabinet_block_not_success(self):
        get=Mock(side_effect=requests.Timeout('secret-url-and-token'))
        with self.assertRaises(rotation.CabinetRotationError) as error:
            rotation.list_cabinet_folders(store_code='test',headers={'Authorization':'test'},http_get=get)
        self.assertEqual(get.call_count,4)
        self.assertNotIn('secret',str(error.exception))

    def test_retry_after_http_date_and_invalid_headers(self):
        with patch.object(retry,'datetime') as clock:
            clock.now.return_value=datetime(2026,11,19,tzinfo=timezone.utc)
            self.assertEqual(retry._delay(response(503,headers={'Retry-After':'Thu, 19 Nov 2026 00:00:12 GMT'}),2),12)
        for raw in ('invalid','NaN','Infinity','-1'):
            self.assertEqual(retry._delay(response(503,headers={'Retry-After':raw}),2),2)

    def test_failed_folder_lookup_does_not_poison_batch_cache(self):
        get=Mock(side_effect=[response(503) for _ in range(4)]+[response(text=folder_list_xml([(10,'root',20)]))])
        resolver=rotation.CachedCabinetUploadFolderResolver()
        with patch.object(rotation.requests,'get',get),patch.object(rotation,'build_rakuten_auth_headers',return_value={'Authorization':'test'}):
            with self.assertRaises(rotation.CabinetRotationError):
                resolver({'folder_id':10,'folder_path':'root'},store_code='test',planned_image_count=1)
            recovered=resolver({'folder_id':10,'folder_path':'root'},store_code='test',planned_image_count=1)
            cached=resolver({'folder_id':10,'folder_path':'root'},store_code='test',planned_image_count=1)
        self.assertEqual(get.call_count,5)
        self.assertEqual(recovered['folder_id'],10)
        self.assertTrue(cached['rotation']['cached'])
        self.assertEqual(cached['rotation']['reserved_file_count_after'],22)

    def test_folder_pagination_retries_same_page_without_duplicate_rows(self):
        first=folder_list_xml([(10,'root',20)]).replace('<folderAllCount>1</folderAllCount>','<folderAllCount>2</folderAllCount>')
        second=folder_list_xml([(11,'root/child',10)]).replace('<folderAllCount>1</folderAllCount>','<folderAllCount>2</folderAllCount>')
        get=Mock(side_effect=[response(text=first),response(503),response(text=second)])
        folders=rotation.list_cabinet_folders(store_code='test',headers={'Authorization':'test'},http_get=get)
        self.assertEqual([f['folder_id'] for f in folders],[10,11])
        self.assertEqual([c.kwargs['params']['offset'] for c in get.call_args_list],[1,2,2])

    def test_bad_xml_and_business_xml_errors_do_not_retry(self):
        for text in ('not XML','<result><status><systemStatus>NG</systemStatus><message>Bad parameter</message></status></result>'):
            get=Mock(return_value=response(text=text))
            with self.assertRaises(rotation.CabinetRotationError):
                rotation.list_cabinet_folders(store_code='test',headers={'Authorization':'test'},http_get=get)
            get.assert_called_once()
        self.sleep.assert_not_called()

    def test_folder_creation_is_not_blindly_repeated(self):
        post=Mock(return_value=response(503))
        with self.assertRaises(rotation.CabinetRotationError):
            rotation.create_cabinet_child_folder(store_code='test',parent_folder_id=10,folder_name='2026111901',
                headers={'Authorization':'test'},http_post=post)
        post.assert_called_once();self.sleep.assert_not_called()

    def test_upload_reopens_all_bytes_at_same_path_and_overwrites(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'product-a.jpg';path.write_bytes(b'image-data-fixture')
            captured=[]
            def post(endpoint,**kwargs):
                captured.append((endpoint,kwargs['data'].copy(),kwargs['files']['file'][0],kwargs['files']['file'][1].read()))
                if len(captured)<3:return response(503)
                return response(text='<result><status><systemStatus>OK</systemStatus></status><cabinetFileInsertResult><resultCode>0</resultCode><FileId>5</FileId></cabinetFileInsertResult></result>')
            session=Mock();session.post.side_effect=post
            request=image.RakutenImageUploadRequest(str(path),path.name,store_code='test',metadata={
                'cabinet_folder_id':10,'cabinet_folder_path':'root','file_path':path.name,'item_location':'https://example.invalid/image.jpg'})
            with patch.object(image,'create_requests_session',return_value=session),patch.object(image,'build_rakuten_auth_headers',return_value={}):
                result=image.upload_image_via_requests(request)
            self.assertEqual(result.upload_status,'uploaded')
            self.assertEqual(len(captured),3)
            self.assertEqual(captured[0],captured[1]);self.assertEqual(captured[1],captured[2])
            self.assertEqual(captured[0][3],b'image-data-fixture')
            self.assertIn('<overWrite>true</overWrite>',captured[0][1]['xml'])
            session.close.assert_called_once()

    def test_upload_timeout_exhaustion_returns_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'a.jpg';path.write_bytes(b'fixture')
            session=Mock();session.post.side_effect=requests.Timeout('secret')
            with patch.object(image,'create_requests_session',return_value=session),patch.object(image,'build_rakuten_auth_headers',return_value={}):
                result=image.upload_image_via_requests(image.RakutenImageUploadRequest(str(path),path.name))
            self.assertEqual(result.upload_status,'failed');self.assertIsNone(result.rakuten_image_url)
            self.assertEqual(session.post.call_count,4);self.assertNotIn('secret',result.error_message)
            session.close.assert_called_once()

if __name__=='__main__':
    unittest.main()
