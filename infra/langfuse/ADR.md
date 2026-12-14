# Локальное S3-хранилище для Langfuse

Статус: принято для локального self-hosted стека.

Langfuse требует S3-совместимое хранилище событий. В Compose используется
SeaweedFS 4.57 в режиме одного узла с постоянным volume, автоматически созданным
bucket и сгенерированными credentials. SeaweedFS входит в список
[официально поддерживаемых Langfuse хранилищ](https://langfuse.com/self-hosting/deployment/infrastructure/blobstorage#seaweedfs).

Образ MinIO из исходного upstream Compose недоступен в текущем окружении
(cgr.dev: HTTP 403); исторические образы Docker Hub/Quay также не загрузились.
SeaweedFS заменяет только S3-компонент. API приложения и адаптер Langfuse
не зависят от реализации хранилища. Кластер и высокая доступность для локального
персонального приложения не требуются.
