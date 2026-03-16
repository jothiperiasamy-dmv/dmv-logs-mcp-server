"""
Deploy S3 CSV Logs Query MCP Server to AWS Lambda.
No Docker needed — ZIP deployment with awslabs.mcp-lambda-handler.
"""

import json
import os
import subprocess
import sys
import shutil
import tempfile
import zipfile
import boto3

# ============================================================================
# CONFIGURATION
# ============================================================================
REGION = "us-west-2"
ACCOUNT_ID = "<YOUR_AWS_ACCOUNT_ID>"
FUNCTION_NAME = "s3-csv-logs-mcp-server"
API_NAME = "s3-csv-logs-mcp-api"
ROLE_NAME = "logs-analysis-mcp-lambda-role"  # Reuse existing role
RUNTIME = "python3.12"
TIMEOUT = 120
MEMORY_SIZE = 256

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


# ============================================================================
# STEP 1: CREATE DEPLOYMENT PACKAGE
# ============================================================================
def create_deployment_package():
    print("\n[Step 1] Creating deployment package...")

    temp_dir = tempfile.mkdtemp()
    package_dir = os.path.join(temp_dir, "package")
    os.makedirs(package_dir)

    try:
        print("  Installing dependencies...")
        subprocess.run([
            sys.executable, "-m", "pip", "install",
            "-t", package_dir,
            "-r", os.path.join(SCRIPT_DIR, "requirements.txt"),
            "--platform", "manylinux2014_x86_64",
            "--implementation", "cp",
            "--python-version", "3.12",
            "--only-binary=:all:",
            "--quiet",
        ], check=True)

        print("  Copying lambda handler...")
        shutil.copy(os.path.join(SCRIPT_DIR, "lambda_handler.py"), package_dir)

        zip_path = os.path.join(SCRIPT_DIR, "deployment.zip")
        if os.path.exists(zip_path):
            os.remove(zip_path)

        print("  Creating zip...")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(package_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    arcname = os.path.relpath(file_path, package_dir)
                    zf.write(file_path, arcname)

        zip_size = os.path.getsize(zip_path) / (1024 * 1024)
        print(f"  Package size: {zip_size:.1f} MB")
        return zip_path

    finally:
        shutil.rmtree(temp_dir)


# ============================================================================
# STEP 2: DEPLOY LAMBDA
# ============================================================================
def deploy_lambda(lambda_client, zip_path):
    print("\n[Step 2] Deploying Lambda function...")

    role_arn = f"arn:aws:iam::{ACCOUNT_ID}:role/{ROLE_NAME}"
    env_vars = {
        "S3_BUCKET": "logs-analysis-mcp",
        "S3_PREFIX": "data/",
        "APP_REGION": REGION,
    }

    with open(zip_path, "rb") as f:
        zip_content = f.read()

    zip_size = len(zip_content) / (1024 * 1024)

    # Use S3 if package > 10MB
    if zip_size > 10:
        s3 = boto3.client("s3", region_name=REGION)
        bucket = "logs-analysis-mcp"
        s3_key = f"deployment/{FUNCTION_NAME}.zip"
        s3.put_object(Bucket=bucket, Key=s3_key, Body=zip_content)
        code_params = {"S3Bucket": bucket, "S3Key": s3_key}
        print(f"  Uploaded to s3://{bucket}/{s3_key} ({zip_size:.1f} MB)")
    else:
        code_params = {"ZipFile": zip_content}

    try:
        lambda_client.get_function(FunctionName=FUNCTION_NAME)
        function_exists = True
    except lambda_client.exceptions.ResourceNotFoundException:
        function_exists = False

    if function_exists:
        print(f"  Updating: {FUNCTION_NAME}")
        lambda_client.update_function_code(FunctionName=FUNCTION_NAME, **code_params)
        waiter = lambda_client.get_waiter("function_updated")
        waiter.wait(FunctionName=FUNCTION_NAME)
        lambda_client.update_function_configuration(
            FunctionName=FUNCTION_NAME,
            Runtime=RUNTIME,
            Handler="lambda_handler.lambda_handler",
            Timeout=TIMEOUT,
            MemorySize=MEMORY_SIZE,
            Environment={"Variables": env_vars},
        )
    else:
        print(f"  Creating: {FUNCTION_NAME}")
        lambda_client.create_function(
            FunctionName=FUNCTION_NAME,
            Runtime=RUNTIME,
            Role=role_arn,
            Handler="lambda_handler.lambda_handler",
            Code=code_params,
            Timeout=TIMEOUT,
            MemorySize=MEMORY_SIZE,
            Environment={"Variables": env_vars},
            Description="MCP Server for querying S3 CSV log files",
        )
        waiter = lambda_client.get_waiter("function_active")
        waiter.wait(FunctionName=FUNCTION_NAME)

    fn = lambda_client.get_function(FunctionName=FUNCTION_NAME)
    arn = fn["Configuration"]["FunctionArn"]
    print(f"  Lambda ARN: {arn}")
    return arn


# ============================================================================
# STEP 3: API GATEWAY
# ============================================================================
def create_api_gateway(apigateway, lambda_client, function_arn):
    print("\n[Step 3] Setting up API Gateway...")

    apis = apigateway.get_apis()
    existing = next((a for a in apis["Items"] if a["Name"] == API_NAME), None)

    if existing:
        api_id = existing["ApiId"]
        api_endpoint = existing["ApiEndpoint"]
        print(f"  Using existing: {API_NAME} ({api_id})")
    else:
        print(f"  Creating: {API_NAME}")
        resp = apigateway.create_api(
            Name=API_NAME,
            ProtocolType="HTTP",
            Target=function_arn,
        )
        api_id = resp["ApiId"]
        api_endpoint = resp["ApiEndpoint"]

        try:
            lambda_client.add_permission(
                FunctionName=FUNCTION_NAME,
                StatementId="api-gateway-invoke",
                Action="lambda:InvokeFunction",
                Principal="apigateway.amazonaws.com",
                SourceArn=f"arn:aws:execute-api:{REGION}:{ACCOUNT_ID}:{api_id}/*",
            )
        except lambda_client.exceptions.ResourceConflictException:
            pass

    mcp_url = api_endpoint
    print(f"  MCP Endpoint: {mcp_url}")
    return mcp_url


# ============================================================================
# MAIN
# ============================================================================
def main():
    print("=" * 60)
    print("Deploying S3 CSV Logs Query MCP Server")
    print("=" * 60)

    lambda_client = boto3.client("lambda", region_name=REGION)
    apigateway = boto3.client("apigatewayv2", region_name=REGION)

    zip_path = create_deployment_package()
    function_arn = deploy_lambda(lambda_client, zip_path)
    mcp_url = create_api_gateway(apigateway, lambda_client, function_arn)

    if os.path.exists(zip_path):
        os.remove(zip_path)

    print("\n" + "=" * 60)
    print("DEPLOYMENT COMPLETE")
    print("=" * 60)
    print(f"\nMCP Endpoint:  {mcp_url}")
    print(f"Lambda:        {FUNCTION_NAME}")
    print(f"API Gateway:   {API_NAME}")
    print(f"\nAdd to Claude MCP config:")
    print(json.dumps({
        "mcpServers": {
            "s3-csv-logs": {
                "type": "url",
                "url": mcp_url,
                "name": "s3-csv-logs-mcp",
            }
        }
    }, indent=2))


if __name__ == "__main__":
    main()
