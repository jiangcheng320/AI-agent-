import sqlite3
import unittest

from ttauto.media.payload_integrity import PayloadIntegrityError, decode_payload, encode_payload


class PayloadIntegrityTests(unittest.TestCase):
    def test_legacy_null_and_empty_object(self):
        self.assertEqual(decode_payload(None), {})
        self.assertEqual(decode_payload('{}'), {})

    def test_malformed_present_payloads(self):
        for raw in ('', ' ', '{', 'null', '[]', '1', '"text"', b'{}'):
            with self.subTest(raw=raw), self.assertRaises(PayloadIntegrityError):
                decode_payload(raw)

    def test_duplicate_keys_at_any_depth(self):
        for raw in ('{"license_history":[],"license_history":[]}', '{"a":{"x":1,"x":2}}'):
            with self.subTest(raw=raw), self.assertRaises(PayloadIntegrityError):
                decode_payload(raw)

    def test_nonfinite_numbers(self):
        for raw in ('{"x":NaN}', '{"x":Infinity}', '{"x":-Infinity}', '{"x":1e999}'):
            with self.subTest(raw=raw), self.assertRaises(PayloadIntegrityError):
                decode_payload(raw)

    def test_invalid_history_shapes(self):
        for history in (None, {}, 'bad', [1], [None]):
            with self.subTest(history=history), self.assertRaises(PayloadIntegrityError):
                encode_payload({'license_history': history})

    def test_invalid_write(self):
        for value in ([], {'x': float('nan')}, {'x': object()}):
            with self.subTest(value=value), self.assertRaises(PayloadIntegrityError):
                encode_payload(value)

    def test_valid_history_round_trip(self):
        value = {'license_history': [{'event_id': '1', 'before': {'x': None}, 'after': {'x': '授权'}}], 'score': 1.5}
        self.assertEqual(decode_payload(encode_payload(value)), value)

    def test_sqlite_corrupt_evidence_preserved_by_rejected_merge(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE media (payload TEXT)')
            raw = '{"license_history": [}'
            db.execute('INSERT INTO media VALUES (?)', (raw,))
            db.commit()
            with self.assertRaises(PayloadIntegrityError), db:
                payload = decode_payload(db.execute('SELECT payload FROM media').fetchone()[0])
                payload['other'] = True
                db.execute('UPDATE media SET payload=?', (encode_payload(payload),))
            self.assertEqual(db.execute('SELECT payload FROM media').fetchone()[0], raw)


if __name__ == '__main__':
    unittest.main()
