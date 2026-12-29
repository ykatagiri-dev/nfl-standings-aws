# Docker Hubのpull制限を避けるため、AWS公開ECRのミラーを使う
FROM public.ecr.aws/docker/library/python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir boto3
COPY aggregate.py .
CMD ["python", "aggregate.py"]
