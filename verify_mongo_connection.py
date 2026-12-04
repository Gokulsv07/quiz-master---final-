import os

from pymongo import MongoClient

def verify_connection():
    # Connect to MongoDB
    uri = os.getenv('MONGO_URI') or os.getenv('DATABASE_URL')
    if not uri:
        raise SystemExit('Set MONGO_URI or DATABASE_URL before verifying MongoDB.')
    client = MongoClient(uri)
    
    try:
        # Try to access the database
        db = client['quiz-master']
        
        # List all collections
        collections = db.list_collection_names()
        print("Successfully connected to MongoDB!")
        print("\nAvailable collections:")
        for collection in collections:
            # Get count of documents in each collection
            count = db[collection].count_documents({})
            print(f"- {collection}: {count} documents")
            
        return True
    except Exception as e:
        print(f"Error connecting to MongoDB: {e}")
        return False
    finally:
        client.close()

if __name__ == '__main__':
    verify_connection()