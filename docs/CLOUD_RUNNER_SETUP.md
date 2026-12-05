# Cloud Runner Setup Guide

This guide covers setting up cloud sandbox runners for Omnigent, including
platform comparisons, pricing, and step-by-step setup instructions.

## Overview

A cloud sandbox runner moves the Omnigent runner from your laptop to a remote
container. Your agent keeps working after you close your laptop, in an isolated
environment with cloud compute.

| Feature | Local Runner | Cloud Sandbox |
|---------|--------------|---------------|
| Availability | Stops when laptop closes | Runs independently |
| Compute | Your CPU and memory | Cloud compute |
| Environment | Local files | Isolated, reproducible |
| Best for | Interactive work | Long-running tasks |

## Supported Cloud Platforms

### Runner Platforms

| Platform | Free Credits | Lifetime Cap | Idle Billing | Resume Time |
|----------|--------------|--------------|--------------|-------------|
| **Blaxel** | $200 | 24h default (configurable) | $0 when idle | ~25ms |
| **Modal** | $30/month | 24 hours | 60s timeout billed | Seconds |
| **Daytona** | $200 | No cap | Runs until deleted | Seconds |
| **Islo** | $50 | No cap (idle-pauses 15 min) | Pauses when idle | Seconds |
| **Databricks** | N/A | Configurable idle-stop | DBU pricing | Seconds |

### Server Hosting Platforms

| Platform | Database | Monthly Cost |
|----------|----------|--------------|
| Railway | Managed Postgres | ~$10-15 |
| Render | Managed Postgres | ~$13 |
| Fly.io | SQLite on volume | ~$5 |
| Databricks | Lakebase (Postgres) | Varies |

---

## Pricing Comparison

### Detailed Compute Rates

| Platform | CPU Rate | Memory Rate | Example (4 GB) |
|----------|----------|-------------|----------------|
| **Modal** (3x sandbox rate) | ~$0.14/core/hr | ~$0.024/GiB/hr | ~$0.24/hr |
| **Blaxel** | Included | $0.041/GB-RAM/hr | ~$0.16/hr |
| **Daytona** | $0.0504/vCPU/hr | $0.0162/GiB/hr | ~$0.12/hr |
| **Islo** | ~$0.07/CPU/hr | ~$0.04/GB/hr | ~$0.25/hr |

### Monthly Cost Estimates

| Usage Pattern | Modal | Blaxel | Daytona | Islo |
|---------------|-------|--------|---------|------|
| Light (2 hrs/day) | ~$14 | ~$10 | ~$7 | ~$15 |
| Medium (8 hrs/day) | ~$58 | ~$39 | ~$29 | ~$60 |
| Always-on (24/7) | ~$175 | ~$120 | ~$86 | ~$180 |

**Key insight**: Blaxel's scale-to-zero billing is most cost-effective for
intermittent workloads where agents aren't active 24/7.

---

## Blaxel vs Modal Comparison

| Feature | Modal | Blaxel |
|---------|-------|--------|
| **Idle Billing** | 60s timeout billed | **$0 when idle** |
| **Resume Time** | Seconds (cold start) | **~25ms** |
| **State Persistence** | Lost on shutdown | **Full memory preserved** |
| **Isolation** | Container-level | Hardware-isolated microVM |
| **GPU Support** | Yes (extensive) | Coming soon |
| **Free Credits** | $30/month recurring | $200 one-time |

### When to Choose Each

**Choose Modal if:**
- You need GPU workloads
- Your sandboxes run continuously for the full 24h lifetime
- You want simpler per-second billing
- You need recurring monthly credits

**Choose Blaxel if:**
- Your agents have bursty/intermittent workloads
- You need instant resume (~25ms)
- You want state preservation between sessions
- Cost efficiency is critical (up to 70% lower for idle-heavy workloads)

---

## Blaxel Setup

**Website**: [https://blaxel.ai](https://blaxel.ai)

### 1. Install Prerequisites

```bash
# Install Omnigent with Blaxel SDK
pip install 'omnigent[blaxel]'

# Install Blaxel CLI (macOS)
brew tap blaxel-ai/blaxel
brew install blaxel

# Log in to your workspace
bl login your-workspace
```

### 2. Server-Managed Setup (Recommended)

Add to your server config (`~/.omnigent/config.yaml`):

```yaml
sandbox:
  provider: blaxel
  server_url: https://your-omnigent-server.com
  blaxel:
    env:
      - OPENAI_API_KEY
      - ANTHROPIC_API_KEY
      - GIT_TOKEN
    # memory_mb: 4096
    # ttl: 24h
```

Set credentials on the server:

```bash
export BL_WORKSPACE=your-workspace
export BL_API_KEY=your-api-key
export OPENAI_API_KEY=sk-...
export GIT_TOKEN=github_pat_...
```

### 3. CLI-Launched Setup (Development)

```bash
# Set credentials to inject
export OPENAI_API_KEY=your-openai-key
export OMNIGENT_BLAXEL_SANDBOX_ENV=OPENAI_API_KEY

# Create sandbox
omnigent sandbox create \
  --provider blaxel \
  --server https://your-host \
  --name omnigent-dev

# Connect as host
omnigent sandbox connect \
  --provider blaxel \
  --sandbox-id <id-from-create> \
  --server https://your-host \
  --host-name blaxel-dev

# Clean up when done
bl delete sandbox <sandbox-id>
```

---

## Modal Setup

**Website**: [https://modal.com](https://modal.com)

### 1. Install Prerequisites

```bash
pip install 'omnigent[modal]'
modal token new  # One-time browser auth
```

### 2. Server-Managed Setup

Add to your server config:

```yaml
sandbox:
  provider: modal
  server_url: https://your-omnigent-server.com
  modal:
    image: ghcr.io/omnigent-ai/omnigent-host:latest
    secrets: [omnigent-llm]  # Modal secrets with LLM API keys
```

Create Modal secrets:

```bash
modal secret create omnigent-llm \
  OPENAI_API_KEY=sk-... \
  ANTHROPIC_API_KEY=sk-ant-...
```

### 3. CLI-Launched Setup

```bash
# Create sandbox
omnigent sandbox create --provider modal

# Connect as host
omnigent sandbox connect \
  --provider modal \
  --sandbox-id <id> \
  --server https://your-host
```

---

## GitHub Actions Integration

You can run Omnigent agents as part of GitHub Actions workflows.

### Option 1: Use the Reusable Action

```yaml
- name: Run Omnigent agent
  uses: omnigent-ai/omnigent/.github/actions/run-omnigent-agent@main
  with:
    pipeline: my-workflow
    model: claude-sonnet-4-20250514
    agent: my-agent
    prompt-file: /tmp/prompt.txt
    output-file: /tmp/output.txt
    gateway-base-url: ${{ secrets.GATEWAY_BASE_URL }}
    llm-api-key: ${{ secrets.LLM_API_KEY }}
```

### Option 2: Run Omnigent Directly

```yaml
name: Run Omnigent Agent
on:
  workflow_dispatch:
    inputs:
      prompt:
        description: 'Prompt for the agent'
        required: true

jobs:
  run-agent:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      
      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      
      - name: Install Omnigent
        run: pip install omnigent
      
      - name: Install Claude Code CLI
        run: |
          curl -fsSL https://claude.ai/install.sh | sh
          echo "$HOME/.claude/bin" >> $GITHUB_PATH
      
      - name: Configure Omnigent
        run: |
          mkdir -p ~/.omnigent
          cat > ~/.omnigent/config.yaml << EOF
          providers:
            anthropic:
              api_key_ref: env:ANTHROPIC_API_KEY
              models:
                default: claude-sonnet-4-20250514
          EOF
      
      - name: Run agent
        run: |
          omnigent run path/to/agent.yaml \
            -p "${{ github.event.inputs.prompt }}" \
            --no-session
        env:
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
```

### GitHub Actions vs Cloud Sandboxes

| Feature | GitHub Actions | Cloud Sandbox |
|---------|----------------|---------------|
| **Cost** | Free (public) / ~$0.008/min | Pay per second |
| **Max Runtime** | 6 hours | 24h+ |
| **State Persistence** | None | Snapshots available |
| **Resume** | No | Yes (Blaxel ~25ms) |
| **Best For** | CI/CD automation | Long-running agents |

---

## Mobile App Connection

The Omnigent mobile app (iOS/Android) can connect to servers deployed on any of
these platforms. **Databricks** has the deepest native integration with:

- Native OAuth authentication
- Secure credential storage (Keychain/Keystore)
- Isolated WebView profiles per workspace
- Automatic session recovery

For other platforms, configure OIDC authentication with the mobile app's
redirect URIs:

- iOS: `ai.omnigent.ios:/oauth/callback`
- Android: `ai.omnigent.android:/oauth/callback`

---

## Quick Start Recommendations

| Use Case | Recommended Platform | Estimated Cost |
|----------|---------------------|----------------|
| **Trying it out** | Blaxel | Free ($200 credits) |
| **Daily development** | Blaxel or Modal | $10-30/month |
| **Always-on agents** | Modal | ~$6-8/month (1 GiB) |
| **CI/CD automation** | GitHub Actions | Free (public repos) |
| **Enterprise/Databricks** | Databricks Sandbox | Included in DBUs |
| **GPU workloads** | Modal | Varies |

---

## Additional Resources

- [Omnigent Deploy Documentation](https://omnigent.ai/docs/deploy/overview)
- [Cloud Sandbox Host Guide](https://omnigent.ai/docs/deploy/cloud-sandbox-host)
- [Blaxel Documentation](https://docs.blaxel.ai)
- [Modal Documentation](https://modal.com/docs)
- [Daytona Documentation](https://www.daytona.io/docs)
