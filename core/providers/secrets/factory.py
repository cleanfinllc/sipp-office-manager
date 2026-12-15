import os

def get_secrets_provider():
    """Return secrets provider based on SECRETS_BACKEND env var.

    SECRETS_BACKEND=gcp  -> GCPSecretsProvider (default when PROJECT_ID is set)
    SECRETS_BACKEND=aws  -> AWSSecretsProvider
    SECRETS_BACKEND=azure -> AzureSecretsProvider (also auto-selected when
                             AZURE_KEY_VAULT_NAME is set — PROJECT_ID is unset
                             on Azure, so the env fallback would otherwise win)
    SECRETS_BACKEND=env  -> EnvSecretsProvider
    """
    backend = os.environ.get("SECRETS_BACKEND", "").lower()
    if backend == "aws" or os.environ.get("CLOUD_PLATFORM") == "aws":
        # CLOUD_PLATFORM=aws auto-select: PROJECT_ID is unset on AWS, so the
        # env fallback below would otherwise win and leave every AWS container
        # reading .env (W12 PR 6 — the same trap Azure hit before the
        # AZURE_KEY_VAULT_NAME auto-select).
        from .aws import AWSSecretsProvider
        return AWSSecretsProvider()
    if backend == "azure" or os.environ.get("AZURE_KEY_VAULT_NAME"):
        from .azure import AzureSecretsProvider
        return AzureSecretsProvider()
    if backend == "env" or not os.environ.get("PROJECT_ID"):
        from .env import EnvSecretsProvider
        return EnvSecretsProvider(env_file=".env")
    from .gcp import GCPSecretsProvider
    return GCPSecretsProvider(project_id=os.environ["PROJECT_ID"])