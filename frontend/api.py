import requests

from .config import API_URL

# Bound the connection wait and allow longer reads for local inference.
UPLOAD_TIMEOUT = (5, 120)
INFERENCE_TIMEOUT = (5, 600)
REPORT_TIMEOUT = (5, 120)


def upload_audio(file):

    response = requests.post(
        f"{API_URL}/audio/upload",
        files={
            "file": (
                file.name,
                file,
                file.type,
            )
        },
        timeout=UPLOAD_TIMEOUT,
    )

    response.raise_for_status()

    return response.json()


def generate_transcript(audio_id):

    response = requests.post(
        f"{API_URL}/transcript/{audio_id}",
        timeout=INFERENCE_TIMEOUT,
    )

    response.raise_for_status()

    return response.json()


def generate_soap(audio_id):

    response = requests.post(
        f"{API_URL}/soap/{audio_id}",
        timeout=INFERENCE_TIMEOUT,
    )

    response.raise_for_status()

    return response.json()


def generate_icd(audio_id, *, assessment=None):

    response = requests.post(
        f"{API_URL}/icd/{audio_id}",
        json={"assessment": assessment} if assessment is not None else None,
        timeout=INFERENCE_TIMEOUT,
    )

    response.raise_for_status()

    return response.json()


def download_report(audio_id):

    response = requests.get(
        f"{API_URL}/report/{audio_id}",
        timeout=REPORT_TIMEOUT,
    )

    response.raise_for_status()

    return response.content
