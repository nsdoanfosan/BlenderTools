import importlib.util
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock


RPC_PATH = Path(__file__).resolve().parents[1] / 'src/addons/send2ue/dependencies/rpc'
PACKAGE = '_send2ue_rpc_reload_tests'
package = types.ModuleType(PACKAGE)
package.__path__ = [str(RPC_PATH)]
sys.modules[PACKAGE] = package
spec = importlib.util.spec_from_file_location(PACKAGE + '.factory', RPC_PATH / 'factory.py')
factory = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = factory
spec.loader.exec_module(factory)
base_server = importlib.import_module(PACKAGE + '.base_server')


class TestRPCReload(unittest.TestCase):
    def test_registration_installs_the_requested_callable_and_replaces_it(self):
        server = base_server.BaseRPCServer.__new__(base_server.BaseRPCServer)
        server.is_thread = False
        server.server = mock.Mock()
        for value in (1, 2):
            server.add_new_callable('probe', f'def probe(): return {value}', [])
            registered, name = server.server.register_function.call_args.args
            self.assertEqual(name, 'probe')
            self.assertEqual(registered(), value)
        self.assertEqual(server.server.register_function.call_count, 2)

    def test_threaded_registration_dispatches_through_the_main_thread_wrapper(self):
        server = mock.Mock(is_thread=True)
        base_server.BaseRPCServer.add_new_callable(server, 'probe', 'def probe(x): return x + 1', [])
        self.assertEqual(server.thread_safe_call.call_args.args[0](4), 5)
        server.server.register_function.assert_called_once_with(server.thread_safe_call.return_value, 'probe')

    def test_missing_or_non_callable_definition_does_not_report_success(self):
        server = mock.Mock(is_thread=False)
        for source in ('def other(): pass', 'probe = 42'):
            with self.assertRaisesRegex(ValueError, 'probe'):
                base_server.BaseRPCServer.add_new_callable(server, 'probe', source, [])
        server.server.register_function.assert_not_called()

    def test_decorated_call_uses_current_function_after_source_lines_move(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'reload_fixture.py'
            original = 'class Calls:\n    @staticmethod\n    def probe():\n        return 1\n'
            path.write_text(original, encoding='utf-8')
            module = types.ModuleType('_send2ue_reload_fixture')
            module.__file__ = str(path)
            sys.modules[module.__name__] = module
            try:
                exec(compile(original, str(path), 'exec'), module.__dict__)
                old_function = module.Calls.probe
                new_source = '\n' * 25 + original.replace('return 1', 'return 2')
                path.write_text(new_source, encoding='utf-8')
                exec(compile(new_source, str(path), 'exec'), module.__dict__)
                client = mock.Mock(marshall_exceptions=False)
                client.proxy.probe.return_value = 2
                rpc = factory.RPCFactory(client)
                self.assertEqual(rpc.run_function_remotely(old_function, ()), 2)
                name, source, _ = client.proxy.add_new_callable.call_args.args
                self.assertEqual(name, 'probe')
                scope = {}
                exec(compile(source, '<rpc>', 'exec'), scope)
                self.assertEqual(scope['probe'](), 2)
            finally:
                sys.modules.pop(module.__name__, None)

    def test_generated_imports_do_not_modify_shared_defaults(self):
        defaults = ['import unreal']
        rpc = factory.RPCFactory(mock.Mock(), default_imports=defaults)
        rpc._get_callstack_references(['def probe():', '    return Path()'],
                                     self.test_generated_imports_do_not_modify_shared_defaults)
        self.assertEqual(defaults, ['import unreal'])


if __name__ == '__main__':
    unittest.main()
