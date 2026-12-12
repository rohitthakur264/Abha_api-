import json
import store

conn = store.get_db_connection()
cur = conn.cursor()
cur.execute(
    "UPDATE abha_consent_requests SET Status = %s, ConsentArtefactIds = %s WHERE PatientId = %s",
    ("GRANTED", json.dumps(["cec8d032-e125-42ea-98cc-bce8c6dddc36"]), "13")
)
conn.commit()
print("Successfully set consent for Patient 13 to GRANTED with artefact cec8d032-e125-42ea-98cc-bce8c6dddc36!")
conn.close()
