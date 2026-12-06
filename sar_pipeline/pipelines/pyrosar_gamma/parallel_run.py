import logging
import os
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from subprocess import run

import backoff
import click
import docker
import numpy as np
import pandas as pd
from dotenv import load_dotenv

from sar_pipeline.utils.aws import aws_profile_exists
from sar_pipeline.utils.general import log_timing

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

CURRENT_DIR = Path(__file__).parent.resolve()
PROJECT_ROOT = CURRENT_DIR.parents[2]

DOTENV_PATH = PROJECT_ROOT / ".env"
DOCKERFILE_DIR = PROJECT_ROOT / "Docker/pyrosar_gamma"

LOCAL_PROCESSING_DIR = PROJECT_ROOT / "sar-processing"

LOCAL_DEM_DIR = LOCAL_PROCESSING_DIR / "downloads/dem/REMA_32"
LOCAL_ORBITS_DIR = LOCAL_PROCESSING_DIR / "downloads/orbits"
LOCAL_SCENES_DIR = LOCAL_PROCESSING_DIR / "downloads/scenes"

LOCAL_PROCESSED_SCENES_DIR = LOCAL_PROCESSING_DIR / "s1_rtc/data/processed_scene"
LOCAL_FINAL_PRODUCTS_DIR = LOCAL_PROCESSING_DIR / "s1_rtc/data/final_product"
LOCAL_TEMP_DIR = LOCAL_PROCESSING_DIR / "s1_rtc/data/temp"

LOCAL_INTERMEDIATE_LIST = [
    LOCAL_DEM_DIR,
    LOCAL_ORBITS_DIR,
    LOCAL_SCENES_DIR,
]

LOCAL_PRODUCT_LIST = [
    LOCAL_PROCESSED_SCENES_DIR,
    LOCAL_FINAL_PRODUCTS_DIR,
]

dotenv_status = load_dotenv(DOTENV_PATH)
if not dotenv_status:
    raise FileNotFoundError(
        f".env file not found at {DOTENV_PATH}. Please create one with the necessary environment variables."
    )

REQUIRED_ENV_VARIABLES = [
    "EARTHDATA_LOGIN",
    "EARTHDATA_PASSWORD",
    "AWS_DEFAULT_REGION",
    "CDSE_LOGIN",
    "CDSE_PASSWORD",
    "AUS_COP_HUB_LOGIN",
    "AUS_COP_HUB_PASSWORD",
    "AUS_COP_HUB_CLIENT_ID",
    "AUS_COP_HUB_CLIENT_SECRET",
    "AWS_REGION",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
]
ENV_VARS = {var: os.getenv(var) for var in REQUIRED_ENV_VARIABLES}
assert all(ENV_VARS.values()), "One or more required environment variables are missing."

AWS_PROFILE_VARS_TO_DROP = [
    "AWS_REGION",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
]

VOLUMES = [
    "/usr/local/GAMMA_SOFTWARE-20230712:/usr/local/GAMMA_SOFTWARE-20230712",
    f"{LOCAL_PROCESSING_DIR}:/app/sar-processing",
]

DOCKER_CLIENT = docker.from_env(timeout=600)


@backoff.on_exception(
    backoff.expo,
    Exception,
    max_tries=3,
)
def clean_up_dir(dir: Path, pattern: str, force_permissions: bool = False) -> bool:
    """
    Clean up files and directories in the specified directory matching the given pattern.

    Args:
        dir (Path): The directory to clean up.
        pattern (str): The pattern to match files and directories.
        force_permissions (bool): If True, change permissions to allow deletion.
    """
    if force_permissions:
        run(["sudo", "chmod", "-R", "777", dir], check=True)
    objects = list(dir.glob(pattern=pattern))
    if len(objects) == 0:
        logger.info(f"No objects found in {dir} to clean up.")
        return False
    for object in objects:
        if object.is_file():
            object.unlink()
        if object.is_dir():
            shutil.rmtree(object)
    logger.info(
        f"Cleaned up {len(objects)} objects in {dir} matching pattern {pattern}."
    )
    return True


def run_docker_container(
    scene: str,
    s3_bucket: str,
    s3_project_folder: str,
    processed_scene_tracking_file_s3_folder: str,
    make_existing_products: bool,
    image_name: str,
    start_time: str,
    clear_intermediate_files: bool,
    delete_local_outputs: bool,
    timeout: int,
    extra_commands: list[str],
) -> tuple[str, int]:

    container_logs_file = f"Container_logs/{start_time}/{scene.replace('/', '_')}.log"

    container = None
    try:
        command = [
            "--scene",
            scene,
            "--s3-bucket",
            s3_bucket,
            "--s3-project-folder",
            s3_project_folder,
            "--processed-scene-tracking-file-s3-folder",
            processed_scene_tracking_file_s3_folder,
            "--make-existing-products",
            str(make_existing_products).lower(),
        ]

        container = DOCKER_CLIENT.containers.run(
            image=image_name,
            command=command + extra_commands,
            volumes=VOLUMES,
            environment=ENV_VARS,
            detach=True,
            auto_remove=False,
        )
        logger.info(f"{scene}: Started container {container.id} for image {image_name}")
        with open(container_logs_file, "wb") as log_file:
            for line in container.logs(stream=True, follow=True):
                log_file.write(line)
        status = container.wait(timeout=timeout)
        if status["StatusCode"] == 0:
            logger.info(f"{scene}: Container for scene {scene} completed successfully.")

            pattern = scene + "*"
            splits = scene.split("_")
            temp_pattern = splits[0] + "*" + splits[1] + "*" + splits[4]

            if clear_intermediate_files:
                for intermediate_dir in LOCAL_INTERMEDIATE_LIST:
                    clean_up_dir(intermediate_dir, pattern, force_permissions=True)
                logger.info(
                    f"{scene}: Cleared intermediate files/folders for scene {scene}."
                )

            if delete_local_outputs:
                for product_dir in LOCAL_PRODUCT_LIST:
                    clean_up_dir(product_dir, pattern, force_permissions=True)

                clean_up_dir(LOCAL_TEMP_DIR, temp_pattern, force_permissions=True)
                logger.info(
                    f"{scene}: Deleted local output files/folders for scene {scene}."
                )

        return scene, status["StatusCode"]
    except Exception as e:
        logger.error(f"{scene}: Error running container for scene {scene}: {e}")
        return scene, -1
    finally:
        if container is not None:
            try:
                container.remove(force=True)
                logger.info(f"{scene}: Container {container.id} removed successfully.")
            except Exception as e:
                logger.error(f"{scene}: Error removing container {container.id}: {e}")


@click.command()
@click.option(
    "--scenes-csv",
    required=True,
    help="Path to the CSV file containing the list of scenes to process.",
)
@click.option(
    "--s3-bucket",
    required=False,
    default="dea-public-data-dev",
    type=str,
    help="The bucket to upload the files",
)
@click.option(
    "--s3-project-folder",
    required=False,
    default="experimental/baseline",
    type=str,
    help="The folder within the bucket to upload the files. Note the "
    "final path follows the pattern in the description of this function.",
)
@click.option(
    "--processed-scene-tracking-file-s3-folder",
    required=False,
    default="projects/s1_nrb/monitoring",
    type=str,
    help="The folder within the project's S3 folder structure to upload the processed scene tracking file. "
    "final path will : {processed_scene_tracking_file_s3_folder}/{acquisition_mode}/processed_scenes ",
)
@click.option(
    "--image-name",
    required=False,
    default="sar-pipeline-pyrosar-gamma:latest",
    help="Name of the Docker image to use for processing.",
)
@click.option(
    "--make-existing-products",
    required=False,
    is_flag=True,
    default=False,
    help="Create the product even if it already exists in the desired s3 bucket path. "
    "WARNING - setting this argument may result in duplicate files.",
)
@click.option(
    "--max-workers", default=10, help="Maximum number of parallel workers to run."
)
@click.option(
    "--clear-intermediate-files",
    is_flag=True,
    default=True,
    help="Clear intermediate files after processing each scene.",
)
@click.option(
    "--delete-local-outputs",
    is_flag=True,
    default=True,
    help="Delete local output files after processing each scene.",
)
@click.option(
    "--general-log-file",
    default="",
    type=str,
    help="Path to the general log file.",
)
@click.option(
    "--container-timeout",
    default="3600",
    type=str,
    help="Timeout for the Docker container in seconds.",
)
@click.option(
    "--extra-commands",
    type=str,
    default="",
    help="Extra commands to pass to the processing script as key-value pairs. "
    "The commands will later be split and passed to the processing script."
    "The format of the passes string should be strictly 'arg1:value1/arg2:value2/...',"
    "for example: 'dem-type:REMA/product-version:1-0-0_...'"
    "Each arg, value pair should be separated by a colon and each pair should be separated by an forward slash.",
)
@click.option(
    "--chunking-config",
    type=str,
    default="1,1,1",
    help="Chunking configuration for running the list of scenes in chunks in the format 'num_chunks,first_chunk_number,last_chunk_number'."
    " The default value '1,1,1' means no chunking is applied. For example '4,1,3' would run the scenes in 4 chunks, starting from chunk 1 to chunk 3 inclusive."
    " NOTE: chunk number is the actual number of the chunk, starting from 1. Inclusive means the last chunk specified will also be processed.",
)
@click.option(
    "--exit-on-failure",
    is_flag=True,
    default=False,
    help="Exit the pipeline immediately if any job fails.",
)
@log_timing
def run_jobs(
    scenes_csv,
    s3_bucket,
    s3_project_folder,
    processed_scene_tracking_file_s3_folder,
    make_existing_products,
    image_name,
    max_workers,
    clear_intermediate_files,
    delete_local_outputs,
    general_log_file,
    container_timeout,
    extra_commands,
    chunking_config,
    exit_on_failure,
):

    if general_log_file != "":
        os.makedirs(os.path.dirname(general_log_file), exist_ok=True)
        file_handler = logging.FileHandler(general_log_file)
        file_handler.setLevel(logging.INFO)
        formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    start_time = datetime.now()
    logger.info("Job started at: " + start_time.strftime("%Y-%m-%d %H-%M-%S"))

    if extra_commands == "":
        extra_commands = []
    else:
        for pair in extra_commands.split("/"):
            parts = pair.split(":")
            assert (
                len(parts) == 2 and all(parts) and not parts[0].startswith("--")
            ), f"Invalid pair: {pair!r}"

        extra_commands = [
            item
            for pair in extra_commands.split("/")
            for item in f"--{pair}".split(":")
        ]
        for i, item in enumerate(extra_commands):
            if item.lower() in ["true", "false"]:
                extra_commands[i] = item.lower()

    if "--aws-profile-name" in extra_commands:
        profile_index = extra_commands.index("--aws-profile-name")
        aws_profile_name = extra_commands[profile_index + 1]
        assert aws_profile_exists(
            aws_profile_name
        ), f"AWS profile '{aws_profile_name}' not found in local configuration."
        aws_profile_dir = os.path.expanduser("~/.aws")
        VOLUMES.append(f"{aws_profile_dir}:/root/.aws:ro")
        logger.info(
            f"AWS profile name {aws_profile_name} detected, mounting AWS configuration directory from {aws_profile_dir}."
        )
        for var in AWS_PROFILE_VARS_TO_DROP:
            if var in os.environ:
                del os.environ[var]
            if var in ENV_VARS:
                del ENV_VARS[var]
            logger.info(f"Dropped AWS profile environment variable: {var}")

    image_checking_client = docker.from_env()
    try:
        image_checking_client.images.get(image_name)
        logger.info(f"Docker image '{image_name}' found locally.")
        image_checking_client.close()
    except docker.errors.ImageNotFound:
        logger.error(
            f"Docker image '{image_name}' not found locally. Trying to build it from the Dockerfile."
        )
        try:
            _, build_logs = image_checking_client.images.build(
                path=str(DOCKERFILE_DIR), tag=image_name, rm=True
            )
            for line in build_logs:
                if "stream" in line:
                    logger.info(line["stream"].strip())
            logger.info(f"Docker image '{image_name}' built successfully.")
            image_checking_client.close()
        except Exception as e:
            logger.error(f"Error building Docker image '{image_name}': {e}")
            return
    except Exception as e:
        logger.error(f"Error checking for Docker image '{image_name}': {e}")
        return

    logger.info(f"Starting parallel processing with image: {image_name}")
    logger.info(f"Scenes CSV: {scenes_csv}")
    logger.info(f"S3 bucket: {s3_bucket}")
    logger.info(f"S3 project folder: {s3_project_folder}")
    logger.info(
        f"Processed scene tracking file S3 folder: {processed_scene_tracking_file_s3_folder}"
    )
    logger.info(f"Make existing products: {make_existing_products}")
    logger.info(f"Maximum workers: {max_workers}")

    os.makedirs(
        f"Container_logs/{start_time.strftime('%Y-%m-%d_%H-%M-%S')}", exist_ok=True
    )
    logger.info(
        f"Container logs will be saved to: Container_logs/{start_time.strftime('%Y-%m-%d_%H-%M-%S')}/"
    )

    success = []
    failed = []

    scenes_df = pd.read_csv(scenes_csv)
    scenes = scenes_df["scene"].tolist()
    logger.info(f"Total scenes to process: {len(scenes)}")

    logger.info(f"Chunking configuration: {chunking_config}")
    num_chunks, first_chunk, last_chunk = map(int, chunking_config.split(","))
    assert num_chunks > 0, "Number of chunks must be positive."
    assert first_chunk > 0, "First chunk index must be positive."
    assert (
        last_chunk <= num_chunks
    ), "Last chunk index must be less than or equal to the total number of chunks."
    assert (
        first_chunk <= last_chunk
    ), "First chunk index must be less than or equal to the last chunk index."
    chunks = [
        list(ch)
        for ch in np.array_split(scenes, num_chunks)[first_chunk - 1 : last_chunk]
    ]
    assert (
        len(chunks) > 0
    ), "No chunks to process. Please check the chunking configuration."
    logger.info(
        "Initial number of chunks: "
        + str(num_chunks)
        + ", Processing from chunk "
        + str(first_chunk)
        + " to "
        + str(last_chunk)
        + " inclusive."
    )
    logger.info(
        f"Processing data in total chunks number: {len(chunks)} chunk{ 's' if len(chunks) > 1 else '' }"
    )

    try:
        for i, chunk in enumerate(chunks):
            logger.info(
                f"Processing chunk {i + 1} of {len(chunks)} chunk{'s' if len(chunks) > 1 else ''} with {len(chunk)} scenes."
            )
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [
                    executor.submit(
                        run_docker_container,
                        scene,
                        s3_bucket,
                        s3_project_folder,
                        processed_scene_tracking_file_s3_folder,
                        make_existing_products,
                        image_name,
                        start_time.strftime("%Y-%m-%d_%H-%M-%S"),
                        clear_intermediate_files,
                        delete_local_outputs,
                        int(container_timeout),
                        extra_commands,
                    )
                    for scene in chunk
                ]

                for future in as_completed(futures):
                    result = future.result()
                    if result:
                        name, code = result
                        if code == 0:
                            success.append(name)
                            status = "SUCCESS"
                            logger.info(f"Job for scene {name} completed successfully.")
                        else:
                            failed.append(name)
                            status = "FAILED"
                            logger.error(
                                f"Job for scene {name} failed with status code {code}."
                            )
                            if exit_on_failure:
                                running_containers = DOCKER_CLIENT.containers.list()
                                for container in running_containers:
                                    container.remove(force=True)
                                    logger.info(
                                        f"Stopped and removed container {container.name}."
                                    )
                                DOCKER_CLIENT.close()
                                raise RuntimeError(
                                    f"Job for scene {name} failed with status code {code}."
                                )
                        logger.info(f"Scene: {name}, Status: {status}")
            logger.info(f"Finished processing chunk {i + 1} of {len(chunks)}.")

        end_time = datetime.now()
        logger.info("Job ended at: " + end_time.strftime("%Y-%m-%d %H-%M-%S"))

        logger.info(f"Total processing time: {str(end_time - start_time)}")

        logger.info(f"Total scenes processed: {len(scenes)}")
        logger.info(f"Successful scenes: {len(success)}")
        logger.info(f"Failed scenes: {len(failed)}")
        logger.info(f"Successfully processed scenes: {success}")
        logger.info(f"Failed scenes: {failed}")
    except Exception as e:
        logger.error(f"Error during parallel execution: {e}")
    finally:
        DOCKER_CLIENT.close()
