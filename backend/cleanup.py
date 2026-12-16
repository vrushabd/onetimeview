import asyncio
import os
from datetime import datetime
from pathlib import Path
from backend.database import SessionLocal
from backend.models import Secret
from backend.storage import (
    delete_file as b2_delete,
    purge_orphaned_b2_files,
    get_storage_servers_status,
)
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


from sqlalchemy import or_

async def cleanup_expired_secrets():
    """Background task to clean up expired secrets and their files"""
    sweep_counter = 0
    while True:
        try:
            db = SessionLocal()
            
            # Find all expired secrets optimally
            # Query for: (view_count >= max_views) OR (expiry_time < now)
            secrets = db.query(Secret).filter(
                or_(
                    Secret.view_count >= Secret.max_views,
                    Secret.expiry_time < datetime.utcnow()
                )
            ).all()
            deleted_count = 0
            
            for secret in secrets:
                if secret.is_expired():
                    # Delete from B2 if exists
                    if secret.cloud_public_id:
                        server = secret.storage_server or "b2_1"
                        try:
                            b2_delete(secret.cloud_public_id, server=server)
                            logger.info(f"Deleted B2 file ({server}): {secret.cloud_public_id}")
                        except Exception as e:
                            logger.error(f"Error deleting B2 file {secret.cloud_public_id} ({server}): {e}")
                    
                    # Delete local file if exists (legacy)
                    if secret.file_path:
                        file_path = Path(secret.file_path)
                        if file_path.exists():
                            try:
                                os.remove(file_path)
                                logger.info(f"Deleted local file: {file_path}")
                            except Exception as e:
                                logger.error(f"Error deleting local file {file_path}: {e}")
                    
                    # Delete secret from database
                    db.delete(secret)
                    deleted_count += 1
                    logger.info(f"Deleted expired secret: {secret.id}")
            
            db.commit()

            # Every 10 minutes (10 sweeps at 60s), run a full orphan sweep on each configured B2 server
            sweep_counter += 1
            if sweep_counter >= 10:
                sweep_counter = 0
                try:
                    keys_by_server = {"b2_1": set(), "b2_2": set()}
                    for s in db.query(Secret).all():
                        if s.cloud_public_id:
                            srv = s.storage_server or "b2_1"
                            keys_by_server.setdefault(srv, set()).add(s.cloud_public_id)
                    for srv_info in get_storage_servers_status():
                        if srv_info["configured"]:
                            srv_id = srv_info["id"]
                            purged = purge_orphaned_b2_files(keys_by_server.get(srv_id, set()), server=srv_id)
                            if purged > 0:
                                logger.info(f"Periodic B2 orphan sweep ({srv_id}) purged {purged} ghost files/markers")
                except Exception as sweep_err:
                    logger.error(f"Error during periodic B2 orphan sweep: {sweep_err}")

            db.close()
            
            if deleted_count > 0:
                logger.info(f"Cleanup completed: {deleted_count} secrets deleted")
            
        except Exception as e:
            logger.error(f"Error in cleanup task: {e}")
        
        # Run every 60 seconds
        await asyncio.sleep(60)


def delete_secret_immediately(secret_id: str):
    """Immediately delete a secret and its associated file"""
    try:
        db = SessionLocal()
        secret = db.query(Secret).filter(Secret.id == secret_id).first()
        
        if secret:
            # Delete from B2 if exists
            if secret.cloud_public_id:
                server = secret.storage_server or "b2_1"
                try:
                    b2_delete(secret.cloud_public_id, server=server)
                    logger.info(f"Deleted B2 file ({server}): {secret.cloud_public_id}")
                except Exception as e:
                    logger.error(f"Error deleting B2 file {secret.cloud_public_id} ({server}): {e}")
            
            # Delete local file if exists (legacy)
            if secret.file_path:
                file_path = Path(secret.file_path)
                if file_path.exists():
                    try:
                        os.remove(file_path)
                        logger.info(f"Deleted local file: {file_path}")
                    except Exception as e:
                        logger.error(f"Error deleting local file {file_path}: {e}")
            
            # Delete from database
            db.delete(secret)
            db.commit()
            logger.info(f"Immediately deleted secret: {secret_id}")
        
        db.close()
        
    except Exception as e:
        logger.error(f"Error in immediate deletion: {e}")
