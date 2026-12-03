"""入站附件：解析消息里的图片/文件、下载到本机、清理过期目录。

判据能直接重跑：``python3 -m pytest tests/test_inbound.py -q``

为什么这几条边界必须钉住：对方给的文件名会被拼进**路径**，下载的字节是**不可信输入**。
一个 ``../../.ssh/id_rsa`` 的文件名就够把"看个附件"变成"写文件到工作目录外面"。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge import inbound


def message(msg_type, content, **extra):
    payload = {'message_id': 'om_1', 'msg_type': msg_type,
               'body': {'content': json.dumps(content, ensure_ascii=False)}}
    payload.update(extra)
    return payload


class FakeTransport:
    """假传输层：按剧本写文件，或按剧本失败。"""

    def __init__(self, size=4, error=None, unsupported=False, symlink_to=None):
        self.size, self.error = size, error
        self.unsupported, self.symlink_to = unsupported, symlink_to
        self.calls = []

    def download_resource(self, message_id, file_key, kind, directory, name):
        self.calls.append((message_id, file_key, kind, name))
        if self.error is not None:
            raise self.error
        if self.unsupported:
            return None
        path = os.path.join(directory, name)
        if self.symlink_to:
            os.symlink(self.symlink_to, path)
            return path
        with open(path, 'wb') as stream:
            stream.write(b'x' * self.size)
        return path


class ParseTests(unittest.TestCase):
    def test_image_and_file_messages(self):
        self.assertEqual(inbound.attachments_of(message('image', {'image_key': 'img_a'})),
                         [{'kind': 'image', 'key': 'img_a', 'name': None}])
        found = inbound.attachments_of(message('file', {'file_key': 'file_a', 'file_name': '表.csv'}))
        self.assertEqual(found, [{'kind': 'file', 'key': 'file_a', 'name': '表.csv'}])

    def test_audio_and_media_are_files(self):
        self.assertEqual(inbound.attachments_of(message('audio', {'file_key': 'file_vo'})),
                         [{'kind': 'file', 'key': 'file_vo', 'name': None}])
        found = inbound.attachments_of(message('media', {'file_key': 'file_v', 'file_name': 'a.mp4'}))
        self.assertEqual(found[0]['name'], 'a.mp4')

    def test_post_collects_embedded_images_and_files(self):
        content = {'title': '看图', 'content': [[
            {'tag': 'text', 'text': '这两张'},
            {'tag': 'img', 'image_key': 'img_1'},
            {'tag': 'img', 'image_key': 'img_2'},
            {'tag': 'file', 'file_key': 'file_1', 'file_name': 'note.md'},
        ]]}
        found = inbound.attachments_of(message('post', content))
        self.assertEqual([item['key'] for item in found], ['img_1', 'img_2', 'file_1'])

    def test_localized_post_is_understood(self):
        content = {'zh_cn': {'title': 't', 'content': [[{'tag': 'img', 'image_key': 'img_z'}]]}}
        self.assertEqual(inbound.attachments_of(message('post', content))[0]['key'], 'img_z')

    def test_text_sticker_and_recalled_messages_have_no_attachments(self):
        self.assertEqual(inbound.attachments_of(message('text', {'text': '你好'})), [])
        self.assertEqual(inbound.attachments_of(message('sticker', {'file_key': 'x'})), [])
        recalled = message('image', {'image_key': 'img_a'}, deleted=True)
        self.assertEqual(inbound.attachments_of(recalled), [])

    def test_broken_content_is_not_a_crash(self):
        broken = {'message_id': 'om_1', 'msg_type': 'image', 'body': {'content': 'not-json'}}
        self.assertEqual(inbound.attachments_of(broken), [])
        self.assertEqual(inbound.attachments_of(None), [])

    def test_count_is_capped(self):
        content = {'content': [[{'tag': 'img', 'image_key': 'img_%d' % i} for i in range(12)]]}
        self.assertEqual(len(inbound.attachments_of(message('post', content))),
                         inbound.MAX_ATTACHMENTS)


class SafeNameTests(unittest.TestCase):
    def test_path_traversal_is_stripped(self):
        self.assertEqual(inbound.safe_name('../../.ssh/id_rsa', 'file', 1), 'id_rsa')
        self.assertEqual(inbound.safe_name('..\\..\\windows\\evil.exe', 'file', 1), 'evil.exe')
        self.assertEqual(inbound.safe_name('/etc/passwd', 'file', 1), 'passwd')

    def test_weird_characters_are_replaced_and_length_is_capped(self):
        self.assertEqual(inbound.safe_name('a b\tc.csv', 'file', 1), 'a_b_c.csv')
        long_name = 'x' * 200 + '.csv'
        self.assertLessEqual(len(inbound.safe_name(long_name, 'file', 1)), 80)

    def test_missing_name_gets_a_default_and_an_extension(self):
        self.assertEqual(inbound.safe_name(None, 'image', 3), 'attachment-3.png')
        self.assertEqual(inbound.safe_name('', 'file', 4), 'attachment-4.bin')
        self.assertEqual(inbound.safe_name('noext', 'image', 1), 'noext.png')

    def test_message_dir_is_never_a_path(self):
        directory = inbound.message_dir('/tmp/home', '../../etc')
        self.assertEqual(os.path.dirname(directory), os.path.join('/tmp/home', 'inbound'))


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.home = Path(self.folder.name)

    def test_downloads_land_inside_the_message_directory(self):
        transport = FakeTransport(size=6)
        staged, error = inbound.download_all(
            transport, self.home, 'om_1',
            [{'kind': 'image', 'key': 'img_a', 'name': None}])
        self.assertEqual(error, '')
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0]['bytes'], 6)
        expected = os.path.join(inbound.message_dir(self.home, 'om_1'), 'attachment-1.png')
        self.assertEqual(staged[0]['path'], expected)
        self.assertTrue(os.path.isfile(expected))
        self.assertEqual(os.stat(expected).st_mode & 0o777, 0o600)

    def test_one_failure_does_not_lose_the_others(self):
        transport = FakeTransport(size=3)
        staged, error = inbound.download_all(
            transport, self.home, 'om_2',
            [{'kind': 'file', 'key': 'file_a', 'name': 'a.txt'},
             {'kind': 'file', 'key': 'file_b', 'name': 'b.txt'}])
        self.assertEqual(len(staged), 2)
        # 换成"这个渠道不支持"的剧本：两个都失败，但必须说清为什么
        staged, error = inbound.download_all(
            FakeTransport(unsupported=True), self.home, 'om_3',
            [{'kind': 'file', 'key': 'k', 'name': 'c.txt'}])
        self.assertEqual(staged, [])
        self.assertIn('不支持下载', error)

    def test_exception_is_reported_not_raised(self):
        staged, error = inbound.download_all(
            FakeTransport(error=RuntimeError('permission denied')), self.home, 'om_4',
            [{'kind': 'image', 'key': 'img_a', 'name': None}])
        self.assertEqual(staged, [])
        self.assertIn('RuntimeError', error)

    def test_oversize_file_is_deleted_and_reported(self):
        staged, error = inbound.download_all(
            FakeTransport(size=64), self.home, 'om_5',
            [{'kind': 'file', 'key': 'k', 'name': 'big.bin'}], max_bytes=8)
        self.assertEqual(staged, [])
        self.assertIn('太大', error)
        leftovers = os.listdir(inbound.message_dir(self.home, 'om_5'))
        self.assertEqual(leftovers, [], '超限的文件不许留在盘上')

    def test_symlink_returned_by_the_transport_is_rejected(self):
        target = self.home / 'outside.txt'
        target.write_text('secret')
        staged, error = inbound.download_all(
            FakeTransport(symlink_to=str(target)), self.home, 'om_6',
            [{'kind': 'file', 'key': 'k', 'name': 'link.txt'}])
        self.assertEqual(staged, [])
        self.assertTrue('不是普通文件' in error or '附件目录外面' in error, error)

    def test_unwritable_root_degrades_instead_of_raising(self):
        blocked = self.home / 'a-file'
        blocked.write_text('x')          # 让 "目录" 这个路径其实是普通文件
        staged, error = inbound.download_all(
            FakeTransport(), blocked, 'om_8',
            [{'kind': 'image', 'key': 'img_a', 'name': None}])
        self.assertEqual(staged, [])
        self.assertIn('目录', error)


class PromptAndCleanupTests(unittest.TestCase):
    def test_placeholder_is_replaced_only_when_attachments_landed(self):
        """附件真下到了，正文就不许再说"未读取附件内容"（两个相反的事实）。"""
        only_attachment = '[image 消息：当前未读取附件内容，请说明问题]'
        self.assertIn('已经下到本机', inbound.replace_placeholder(only_attachment))
        # 真机 2026-11-30：富文本里的内联图片是**另一种**占位符，混在正文里
        inline = '@某人\n这张图里有哪几种颜色？\n[图片，尚未读取像素]'
        replaced = inbound.replace_placeholder(inline)
        self.assertIn('图片已下到本机', replaced)
        self.assertIn('这张图里有哪几种颜色', replaced, '只换占位符那一行，正文要留着')
        self.assertEqual(inbound.replace_placeholder('普通正文'), '普通正文')
        self.assertEqual(inbound.replace_placeholder(None), None)

    def test_two_attachments_with_the_same_name_do_not_overwrite_each_other(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            transport = FakeTransport(size=3)
            staged, error = inbound.download_all(
                transport, home, 'om_same',
                [{'kind': 'image', 'key': 'img_1', 'name': '图.png'},
                 {'kind': 'image', 'key': 'img_2', 'name': '图.png'}])
            self.assertEqual(error, '')
            self.assertEqual(len(staged), 2)
            self.assertNotEqual(staged[0]['path'], staged[1]['path'],
                                '同名不许互相覆盖：模型会以为读了两张，其实只剩一张')

    def test_names_starting_with_a_dash_are_prefixed(self):
        """`--file -rf.csv` 会被 lark-cli 当成旗标：名字是我们造的，加前缀就完了。"""
        self.assertTrue(inbound.safe_name('-rf.csv', 'file', 1).startswith('_'))

    def test_root_directory_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            inbound.download_all(FakeTransport(), home, 'om_perm',
                                 [{'kind': 'image', 'key': 'img_a', 'name': None}])
            self.assertEqual(os.stat(inbound.inbound_root(home)).st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(inbound.message_dir(home, 'om_perm')).st_mode & 0o777, 0o700)

    def test_message_dir_never_escapes_even_for_dot_names(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            for token in ('.', '..', '../..', ''):
                directory_path = inbound.message_dir(home, token)
                self.assertEqual(os.path.dirname(os.path.realpath(directory_path)),
                                 os.path.realpath(inbound.inbound_root(home)))

    def test_cleanup_removes_only_expired_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            old = Path(inbound.message_dir(home, 'om_old'))
            fresh = Path(inbound.message_dir(home, 'om_new'))
            old.mkdir(parents=True)
            fresh.mkdir(parents=True)
            (old / 'f.txt').write_text('x')
            past = time.time() - 30 * 86400
            os.utime(str(old), (past, past))
            removed = inbound.cleanup(home, keep_days=7, now=time.time())
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())

    def test_cleanup_on_a_missing_root_is_a_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(inbound.cleanup(Path(directory)), 0)


if __name__ == '__main__':
    unittest.main()
