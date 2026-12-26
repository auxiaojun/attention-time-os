import pathlib, unittest
SRC = pathlib.Path(__file__).parent.parent / "pin_pipe.py"
class TestPipeCleanup(unittest.TestCase):
    def test_step6(self):
        s = SRC.read_text(encoding="utf-8")
        self.assertIn("FlushFileBuffers(handle)", s)
        self.assertIn("nMaxInstances=4", s)
        self.assertNotIn("0x00080000", s)
if __name__ == "__main__":
    unittest.main()
