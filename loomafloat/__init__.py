"""Looma Float для авторов сервисов: SDK вызовов моделей и CLI `looma`.

    from loomafloat import Looma

    looma = Looma()
    print(looma.chat("nvidia/Qwen3.8-Flash-Next-NVFP4", "Привет!"))

В процессе сервиса ключ и адрес API платформа кладёт в окружение сама
(`LOOMA_APP_TOKEN`, `LOOMA_API_URL`); на машине автора — `looma login`.
"""

#: Настоящий номер выпуска: по нему площадка и skills узнают старый kit
#: (решение владельца 04.12.2026). Поднимается с каждым выпуском.
__version__ = "0.15.1"

from loomafloat.client import (Answer, Apps, Job, Looma, MethodContext, Video, client_of, consent_url,  # noqa: E402
                               person_of, rights_of)
from loomafloat.http import LoomaError  # noqa: E402

__all__ = ["Answer", "Apps", "Job", "Looma", "LoomaError", "MethodContext", "Video", "__version__",
           "client_of", "consent_url", "person_of", "rights_of"]
