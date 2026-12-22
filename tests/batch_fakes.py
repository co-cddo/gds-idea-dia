"""Fakes for the command tests of the stages that use Bedrock batch jobs."""


class FakeBatchService:
    """Stands in for `BedrockBatch`: remembers its settings and the jobs, and finishes a job when told to."""

    instances: list = []
    submitted: list = []
    finished: dict = {}

    def __init__(self, bedrock, s3, config, settings):
        self.settings = settings
        self.config = config
        FakeBatchService.instances.append(self)

    def submit(self, records):
        from dia.extraction.batch import JobRef, Submission

        FakeBatchService.submitted.append(list(records))
        n = len(FakeBatchService.submitted)
        return Submission(JobRef(f"arn:job/{n}", f"manifest/{n}.json"), len(records), 100 - len(records))

    def status(self, job):
        from dia.extraction.batch import JobState, JobStatus

        if job.job_arn in FakeBatchService.finished:
            return JobStatus(JobState.FINISHED, None, "Completed")
        return JobStatus(JobState.RUNNING, None, "InProgress")

    def collect(self, job):
        return FakeBatchService.finished[job.job_arn]

    def job_size(self, job):
        return 4, 96


def runtime_config():
    from dia.runtime_config import RuntimeConfig

    return RuntimeConfig(
        neptune_endpoint="neptune.example",
        opensearch_endpoint="search.example",
        cluster_name="cluster",
        task_definition_arn="arn:task",
        subnet_ids=["subnet-1"],
        security_group_id="sg-1",
        log_group="/dia-task-dev",
        batch_role_arn="arn:aws:iam::111122223333:role/dia-batch-inference-dev",
    )
