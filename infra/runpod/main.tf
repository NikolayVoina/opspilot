# Our own model on a rented GPU: vLLM as a RunPod Serverless endpoint.
# AWS gave this account no GPU quota, so the GPU comes from RunPod; LiteLLM calls it as `selfhosted`.
# With no requests there are no workers and nothing to pay: a worker starts on the first request
# and stops after `idle_seconds` without one.

variable "workers_max" {
  description = "Most GPU workers at once. 0 switches the endpoint off without deleting it"
  type        = number
  default     = 1

  validation {
    condition     = var.workers_max >= 0 && var.workers_max <= 2
    error_message = "0 to 2: every worker is one more GPU paid by the second."
  }
}

variable "idle_seconds" {
  description = "How long an idle worker waits for the next request before it stops"
  type        = number
  default     = 300
}

variable "gpu_type" {
  description = "The GPU to run on; the endpoint takes any card of the same RunPod pool and price"
  type        = string
  default     = "NVIDIA L4" # 24 GB: a 4-bit 7B model with room for the KV cache
}

# The serverless pool this card belongs to, from RunPod's catalog, so no pool id is guessed.
data "runpod_gpu_type" "this" {
  id = var.gpu_type
}

resource "runpod_serverless_endpoint" "selfhosted" {
  name = "opspilot-selfhosted"

  # RunPod's vLLM worker: vLLM 0.34.0, the same version as the Helm chart. Pinned by digest.
  image = "runpod/worker-v1-vllm:v2.32.2@sha256:8aeafca506aca216f6a665af076d2b2e2eecfc51d20fbaed9a9d662ba2dc1e8c"

  # A queue in front of the workers: a request that arrives while a worker is still starting
  # waits for it, instead of failing as it would with a plain load balancer.
  endpoint_type = "QUEUE"
  gpu_pools     = [data.runpod_gpu_type.this.pool]
  gpu_count     = 1
  flashboot     = "FLASHBOOT" # keeps a snapshot of a stopped worker, so the next start is faster

  # Add a worker when a request has waited 4 seconds; never keep one running for nothing.
  scaling_type  = "QUEUE_DELAY"
  scaling_value = 4
  workers_min   = 0
  workers_max   = var.workers_max
  idle_timeout  = var.idle_seconds
  timeout       = 600000 # ms. Kills a stuck request after 10 minutes, so it cannot bill for hours
  disk          = 30     # GB: the image, and the model downloaded at start (about 5.5 GB)

  # The worker turns each variable into the vLLM flag of the same name.
  env = {
    MODEL_NAME                        = "Qwen/Qwen2.5-7B-Instruct-AWQ" # the model of the Helm chart
    OPENAI_SERVED_MODEL_NAME_OVERRIDE = "selfhosted"                   # the name LiteLLM asks for
    MAX_MODEL_LEN                     = "8192"
    GPU_MEMORY_UTILIZATION            = "0.9"
    MAX_CONCURRENCY                   = "16" # requests one worker takes at once; the rest wait in the queue
  }
}

output "endpoint_id" {
  value = runpod_serverless_endpoint.selfhosted.id
}

output "gpu_pool" {
  value = data.runpod_gpu_type.this.pool
}

# Give this to LiteLLM as SELFHOSTED_BASE_URL.
output "openai_base_url" {
  value = "https://api.runpod.ai/v2/${runpod_serverless_endpoint.selfhosted.id}/openai/v1"
}
