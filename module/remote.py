import os
import shutil
import signal
import subprocess
import logging
import time
from module.util import Util
from dotenv import load_dotenv
from module.record import Record

logging.basicConfig(
    filename="yuki.log", 
    level=logging.DEBUG,
    datefmt='%Y-%m-%d %H:%M:%S',
    format='%(asctime)s - %(levelname)s - %(message)s')

class Remote:

    @staticmethod
    def copyto(record: Record, file_id, path_to_file, path_to_dest, file_transfer_tool="rsync"):


        match file_transfer_tool:
            case "rsync":
                copy_command = Remote.generate_rsync_copy_commands(path_to_file, path_to_dest)
            case "rclone":
                copy_command = Remote.generate_rclone_copy_commands(path_to_file, path_to_dest)
            case _:
                logging.debug("Unknown file transfer tool: " + file_transfer_tool)
                record.set_error(file_id, "Unknown file transfer tool: " + file_transfer_tool)
                return

        logging.info(f"Command: {copy_command}")

        try:
            file_size = os.path.getsize(path_to_file)
        except OSError as e:
            logging.error(f"Unable to get file size: {e}")
            file_size = 0

        start_time = time.monotonic()


        p = subprocess.Popen(
            copy_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True
        )

        try:
            stdout, _ = p.communicate(timeout=3600)  # 1 hour
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)

            stdout, _ = p.communicate()  # clean up remaining output

            elapsed = time.monotonic() - start_time
            
            record.set_error(file_id, "Transfer timed out")

            logging.error(
                f"Transfer timed out: {path_to_file}, "
                f"elapsed={elapsed:.2f}s"
            )
            return

        elapsed = time.monotonic() - start_time

        return_code = p.returncode

        if return_code != 0:
            error_msg = (
                f"Error: {file_transfer_tool} exited with non-zero status "
                f"filename: {path_to_file}, errorcode: {return_code}"
            )
            logging.debug(error_msg)
            logging.debug(f"STDOUT:  {stdout}")
            logging.debug(f"Error command: {copy_command}")
            record.set_error(file_id, error_msg)
            return
        
        logging.info(f"Copied {path_to_file} to {path_to_dest}")
        average_speed = Util.calculate_avg_speed(elapsed, file_size)

        record.mark_as_finished(file_id, average_speed)
        return

    @staticmethod
    def generate_rclone_copy_commands(path_to_file, path_to_dest):
        return [
            "rclone",
            "copyto",
            path_to_file,
            path_to_dest,
            "--multi-thread-streams=4",
            "--multi-thread-cutoff=300M",
            "--retries=10",
            "--low-level-retries=20",
            "--timeout=1h",
            "--bwlimit=11M",
            "--partial-suffix=.partial",
            "--log-file=yuki_rclone.log"
        ]
    
    @staticmethod
    def generate_rsync_copy_commands(path_to_file, path_to_dest):
        return [
            "rsync",
            "-av",
            "--partial",
            "--partial-dir=../.rsync-partial",
            "--log-file=yuki_rsync.log",
            "--stats",
            "--itemize-changes",
            "--timeout=360",
            path_to_file,
            path_to_dest
        ]

