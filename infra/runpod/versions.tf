terraform {
  required_version = "~> 1.17"

  required_providers {
    # RunPod's own provider. 2.0.0 is the newest release older than 7 days (ADR-0012).
    runpod = {
      source  = "runpod/runpod"
      version = "2.0.0"
    }
  }

  # The same bucket as the AWS stacks, its own key. The bucket name is passed at init:
  # -backend-config="bucket=..."
  backend "s3" {
    key          = "runpod.tfstate"
    region       = "eu-central-1"
    encrypt      = true
    use_lockfile = true
  }
}

# Reads the key from RUNPOD_API_KEY, so it is never written in a file or in the state.
provider "runpod" {}
