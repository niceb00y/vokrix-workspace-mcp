# vokrix-workspace-mcp

The Vokrix workspace MCP server as a container: the seven workspace tools
(read_file, list_dir, glob, grep, write_file, edit_file, run_command) over HTTP
JSON-RPC, rooted at /data.

Same code as Resources/workspace-mcp in niceb00y/vokrix-product-terminal, with two
container edits: HOST comes from WORKSPACE_HOST and WORKSPACE_ROOT defaults to /data
when it exists.

Endpoints: GET /health -> {ok, root, tools} and POST /<token>/mcp.

Env: WORKSPACE_TOKEN (required in the container), WORKSPACE_HOST, WORKSPACE_ROOT,
WORKSPACE_HTTP_PORT (default 7341).

Deploy: deploy_service(name="workspace", repo="https://github.com/niceb00y/vokrix-workspace-mcp.git",
port=7341, vcpu=0.5, mem_mb=512, volume_gb=2,
env={"WORKSPACE_ROOT":"/data","WORKSPACE_HOST":"0.0.0.0","WORKSPACE_TOKEN":"<random>"}).

The volume at /data is the project folder and survives redeploys and env changes.
