import errno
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
            case "hardlink":
                Remote.hardlink(record, file_id, path_to_file, path_to_dest)
                return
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

        record.mark_as_finished(file_id, average_speed, elapsed, file_size)
        return

    @staticmethod
    def generate_rclone_copy_commands(path_to_file, path_to_dest):
        load_dotenv()

        command = [
            "rclone",
            "copyto",
            path_to_file,
            path_to_dest,
            "--retries=10",
            "--low-level-retries=20",
            "--timeout=1h",
            "--partial-suffix=.partial",
            "--log-file=yuki_rclone.log"
        ]

        optional_args = {
            "--multi-thread-streams": os.getenv("RCLONE_MULTI_STREAM_THREAD"),
            "--multi-thread-cutoff": os.getenv("RCLONE_MULTI_THREAD_CUTOFF"),
            "--bwlimit": os.getenv("RCLONE_BW_LIMIT"),
        }

        for option, value in optional_args.items():
            if value:
                command.append(f"{option}={value}")

        return command
        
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

    @staticmethod
    def hardlink(record: Record, file_id, path_to_file, path_to_dest,
                 fallback_tool=None, overwrite=False):
        """
        Create a hard link from path_to_file at path_to_dest.

        - Hard links only work on the same filesystem. If they cross
          filesystems (EXDEV) and fallback_tool is set ("rsync"/"rclone"),
          fall back to a real copy via Remote.copyto().
        - overwrite=True replaces an existing destination file.
        """
        start_time = time.monotonic()

        # Validate source
        if not os.path.isfile(path_to_file):
            error_msg = f"Source file does not exist or is not a file: {path_to_file}"
            logging.error(error_msg)
            record.set_error(file_id, error_msg)
            return

        try:
            file_size = os.path.getsize(path_to_file)
        except OSError as e:
            logging.error(f"Unable to get file size: {e}")
            file_size = 0

        # If dest is a directory, link inside it using the source filename
        if os.path.isdir(path_to_dest):
            path_to_dest = os.path.join(path_to_dest, os.path.basename(path_to_file))

        # Make sure the destination directory exists
        dest_dir = os.path.dirname(os.path.abspath(path_to_dest))
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as e:
            error_msg = f"Unable to create destination directory {dest_dir}: {e}"
            logging.error(error_msg)
            record.set_error(file_id, error_msg)
            return

        # Handle existing destination
        if os.path.lexists(path_to_dest):
            # Already the same file (same inode)? Nothing to do.
            try:
                if os.path.samefile(path_to_file, path_to_dest):
                    logging.info(f"Already hard linked: {path_to_dest}")
                    elapsed = time.monotonic() - start_time
                    record.mark_as_finished(
                        file_id,
                        Util.calculate_avg_speed(elapsed, file_size),
                        elapsed,
                        file_size,
                    )
                    return
            except OSError:
                pass

            if not overwrite:
                error_msg = f"Destination already exists: {path_to_dest}"
                logging.error(error_msg)
                record.set_error(file_id, error_msg)
                return

            # Link to a temp name first, then atomically replace
            tmp_dest = f"{path_to_dest}.hardlink-tmp"
            try:
                if os.path.lexists(tmp_dest):
                    os.remove(tmp_dest)
                os.link(path_to_file, tmp_dest)
                os.replace(tmp_dest, path_to_dest)
            except OSError as e:
                if os.path.lexists(tmp_dest):
                    os.remove(tmp_dest)
                Remote._handle_hardlink_error(
                    e, record, file_id, path_to_file, path_to_dest, fallback_tool
                )
                return
        else:
            try:
                os.link(path_to_file, path_to_dest)
            except OSError as e:
                Remote._handle_hardlink_error(
                    e, record, file_id, path_to_file, path_to_dest, fallback_tool
                )
                return

        elapsed = time.monotonic() - start_time
        logging.info(f"Hard linked {path_to_file} -> {path_to_dest}")

        average_speed = Util.calculate_avg_speed(elapsed, file_size)
        record.mark_as_finished(file_id, average_speed, elapsed, file_size)

    @staticmethod
    def _handle_hardlink_error(e, record, file_id, path_to_file, path_to_dest, fallback_tool):
        # Cross-device link: hard links can't span filesystems
        if e.errno == errno.EXDEV and fallback_tool:
            logging.warning(
                f"Cross-filesystem hard link not possible for {path_to_file}, "
                f"falling back to {fallback_tool}"
            )
            Remote.copyto(record, file_id, path_to_file, path_to_dest, fallback_tool)
            return

        if e.errno == errno.EXDEV:
            error_msg = (
                f"Cannot hard link across filesystems: {path_to_file} -> {path_to_dest}"
            )
        elif e.errno == errno.EPERM:
            error_msg = (
                f"Filesystem does not support hard links or permission denied: "
                f"{path_to_dest}"
            )
        elif e.errno == errno.EMLINK:
            error_msg = f"Too many links to file: {path_to_file}"
        else:
            error_msg = f"Hard link failed: {path_to_file} -> {path_to_dest}: {e}"

        logging.error(error_msg)
        record.set_error(file_id, error_msg)