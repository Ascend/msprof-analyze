# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2024 Huawei Technologies Co.,Ltd.
#
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#
#          http://license.coscl.org.cn/MulanPSL2
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
# -------------------------------------------------------------------------
"""Regression coverage for configurable size limits without large fixtures."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msprof_analyze.advisor.utils.file import FileOpen
from msprof_analyze.advisor.utils.utils import check_path_valid
from msprof_analyze.cluster_analyse.common_func.empty_class import EmptyClass
from msprof_analyze.prof_common.additional_args_manager import AdditionalArgsManager
from msprof_analyze.prof_common.constant import Constant
from msprof_analyze.prof_common.database_service import DatabaseService
from msprof_analyze.prof_common.db_manager import DBManager
from msprof_analyze.prof_common.file_manager import FileManager, check_db_path_valid
from msprof_analyze.prof_common.file_size import FileSizeError, check_file_size
from msprof_analyze.prof_common.path_manager import PathManager


class TestFileSize(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        for name in ('MSPROF_ANALYZE_MAX_FILE_SIZE_GIB', 'MSPROF_ANALYZE_MAX_TEXT_SIZE_GIB'):
            os.environ.pop(name, None)
        force = patch.object(AdditionalArgsManager(), '_force', False)
        force.start()
        self.addCleanup(force.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.paths = {}
        for suffix, content in [('json', '{"value": 1}'), ('yaml', 'value: 1'),
                                ('csv', 'value\n1\n'), ('txt', 'value')]:
            path = Path(self.temp.name) / ('test.' + suffix)
            path.write_text(content)
            self.paths[suffix] = str(path)
        self.db_path = str(Path(self.temp.name) / 'test.db')
        with sqlite3.connect(self.db_path) as connection:
            connection.execute('CREATE TABLE example (value INTEGER)')

    def readers(self):
        return [(FileManager.read_json_file, 'json', {'value': 1}),
                (FileManager.read_yaml_file, 'yaml', {'value': 1}),
                (FileManager.read_csv_file, 'csv', [{'value': '1'}]),
                (FileManager.read_common_file, 'txt', 'value')]

    def test_readers_accept_boundary_and_reject_oversize_before_open(self):
        for reader, suffix, expected in self.readers():
            limit = Constant.MAX_COMMON_SIZE if suffix == 'txt' else Constant.MAX_DATA_FILE_SIZE
            for size in (limit - 1, limit):
                with self.subTest(reader=reader.__name__, size=size), patch('os.path.getsize', return_value=size):
                    self.assertEqual(reader(self.paths[suffix]), expected)
            with self.subTest(reader=reader.__name__), patch('os.path.getsize', return_value=limit + 1):
                with patch('builtins.open') as opened, self.assertRaises(FileSizeError) as error:
                    reader(self.paths[suffix])
                opened.assert_not_called()
                self.assertIn(self.paths[suffix], str(error.exception))
                self.assertIn(str(limit + 1), str(error.exception))
                self.assertIn(str(limit), str(error.exception))

    def test_previously_blocked_sizes_are_read(self):
        for reader, suffix, expected in self.readers():
            size = (2 if suffix == 'txt' else 12) * 1024**3
            with self.subTest(reader=reader.__name__), patch('os.path.getsize', return_value=size):
                self.assertEqual(reader(self.paths[suffix]), expected)

    def test_configuration_applies_to_every_shared_entry(self):
        os.environ['MSPROF_ANALYZE_MAX_FILE_SIZE_GIB'] = '60'
        os.environ['MSPROF_ANALYZE_MAX_TEXT_SIZE_GIB'] = '20'
        for reader, suffix, expected in self.readers():
            limit = (20 if suffix == 'txt' else 60) * 1024**3
            path = self.paths[suffix]
            with self.subTest(suffix=suffix), patch('os.path.getsize', return_value=limit):
                PathManager.check_file_size(path)
                FileManager.check_file_size(path)
                self.assertEqual(reader(path), expected)
            with patch('os.path.getsize', return_value=limit + 1):
                for checker in (PathManager.check_file_size, FileManager.check_file_size, reader):
                    with self.assertRaises(FileSizeError):
                        checker(path)
        with patch('os.path.getsize', return_value=60 * 1024**3):
            self.assertTrue(check_db_path_valid(self.db_path))
        with patch('os.path.getsize', return_value=60 * 1024**3 + 1):
            self.assertFalse(check_db_path_valid(self.db_path))

    def test_invalid_environment_is_explicit(self):
        for name, text in [('MSPROF_ANALYZE_MAX_FILE_SIZE_GIB', False),
                           ('MSPROF_ANALYZE_MAX_TEXT_SIZE_GIB', True)]:
            for value in ('', '0', '-1', '1.5', 'invalid', ' 50', '５０'):
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                    with self.assertRaisesRegex(ValueError, name):
                        check_file_size(self.paths['txt'], text=text)

    def test_force_preserves_reading_and_bypasses_invalid_configuration(self):
        AdditionalArgsManager()._force = True
        os.environ['MSPROF_ANALYZE_MAX_FILE_SIZE_GIB'] = 'invalid'
        os.environ['MSPROF_ANALYZE_MAX_TEXT_SIZE_GIB'] = 'invalid'
        with patch('os.path.getsize', return_value=100 * 1024**3):
            for reader, suffix, expected in self.readers():
                PathManager.check_file_size(self.paths[suffix])
                FileManager.check_file_size(self.paths[suffix])
                self.assertEqual(reader(self.paths[suffix]), expected)
            self.assertTrue(check_db_path_valid(self.db_path))

    def test_db_oversize_is_skipped_without_interrupting_analysis(self):
        with patch('os.path.getsize', return_value=Constant.MAX_READ_DB_FILE_BYTES + 1):
            self.assertFalse(check_db_path_valid(self.db_path))
            conn, curs = DBManager.create_connect_db(self.db_path)
            self.assertIsInstance(conn, EmptyClass)
            self.assertIsInstance(curs, EmptyClass)
            self.assertTrue(check_db_path_valid(self.db_path, is_create=True))
        with patch('os.path.getsize', return_value=21 * 1024**3):
            self.assertTrue(check_db_path_valid(self.db_path))

    def test_database_service_query_data_skips_oversize_db(self):
        service = DatabaseService(self.db_path, None)
        service.add_table_for_query('example', ['value'])
        with patch('os.path.getsize', return_value=Constant.MAX_READ_DB_FILE_BYTES + 1):
            self.assertEqual(service.query_data(), {})

    def test_explicit_db_limit_takes_precedence(self):
        os.environ['MSPROF_ANALYZE_MAX_FILE_SIZE_GIB'] = 'invalid'
        with patch('os.path.getsize', return_value=1024):
            self.assertTrue(check_db_path_valid(self.db_path, max_size=1024))
            self.assertFalse(check_db_path_valid(self.db_path, max_size=1023))

    def test_size_configuration_keeps_path_validation(self):
        os.environ['MSPROF_ANALYZE_MAX_FILE_SIZE_GIB'] = '60'
        with patch.object(PathManager, 'check_path_owner_consistent') as owner:
            with patch.object(PathManager, 'check_path_readable') as readable:
                with patch.object(PathManager, 'check_others_writable') as writable:
                    FileManager.read_json_file(self.paths['json'])
        owner.assert_called_once_with([self.paths['json']])
        readable.assert_called_once_with(self.paths['json'])
        writable.assert_called_once_with(self.paths['json'])

    def test_advisor_independent_limit_is_retained(self):
        AdditionalArgsManager()._force = True
        os.environ['MSPROF_ANALYZE_MAX_FILE_SIZE_GIB'] = '100'
        limit = Constant.MAX_READ_FILE_BYTES
        path = self.paths['json']
        with patch('os.path.getsize', return_value=limit):
            self.assertTrue(check_path_valid(path))
            with FileOpen(path) as opened:
                self.assertIsNotNone(opened.file_reader)
        with patch('os.path.getsize', return_value=limit + 1):
            with self.assertRaises(OSError):
                check_path_valid(path)
            with patch('builtins.open') as opened, self.assertRaises(OSError):
                with FileOpen(path):
                    self.fail('Oversized input must not be opened')
            opened.assert_not_called()
            with FileOpen(path, max_size=limit + 1) as opened:
                self.assertIsNotNone(opened.file_reader)

    def test_missing_path_still_fails_with_force(self):
        AdditionalArgsManager()._force = True
        with self.assertRaises(FileNotFoundError):
            PathManager.check_file_size(str(Path(self.temp.name) / 'missing.csv'))


if __name__ == '__main__':
    unittest.main()
