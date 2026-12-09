from django.test import SimpleTestCase, override_settings

from apps.data_store.oss_storage import AliyunOSSStorage, build_oss_key, public_oss_url


@override_settings(
    OSS_ACCESS_ID="id",
    OSS_ACCESS_KEY="secret",
    OSS_BUCKET="yizhichan",
    OSS_ENDPOINT="oss-cn-hangzhou.aliyuncs.com",
    OSS_DOMAIN="https://yizhichan.oss-cn-hangzhou.aliyuncs.com",
    OSS_PREFIX="erp",
)
class OssStorageHelpersTests(SimpleTestCase):
    def test_build_oss_key_adds_prefix_once(self):
        self.assertEqual(build_oss_key("business_documents/a.pdf"), "erp/business_documents/a.pdf")
        self.assertEqual(build_oss_key("erp/business_documents/a.pdf"), "erp/business_documents/a.pdf")

    def test_public_url_uses_bucket_https_domain(self):
        url = public_oss_url("business_documents/a.pdf")
        self.assertEqual(
            url,
            "https://yizhichan.oss-cn-hangzhou.aliyuncs.com/erp/business_documents/a.pdf",
        )

    def test_storage_url_does_not_expose_oss_link(self):
        storage = AliyunOSSStorage()
        with self.assertRaises(NotImplementedError):
            storage.url("business_documents/a.pdf")
