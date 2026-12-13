# Test MySQL Wrapper Logic
class RowWrapper(dict):
    def __init__(self, d: dict):
        super().__init__(d)
        self._vals = list(d.values())

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._vals[key]
        return super().__getitem__(key)

r = RowWrapper({"COUNT(*)": 5, "PatientId": "145", "Name": "Rohan"})
assert r[0] == 5, f"Index access failed: {r[0]}"
assert r["PatientId"] == "145", f"Key access failed: {r['PatientId']}"
assert r.get("Name") == "Rohan", f"Get access failed: {r.get('Name')}"
print("RowWrapper test PASSED!")
