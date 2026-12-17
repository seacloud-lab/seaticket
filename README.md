# SeaTicket

SeaTicket is an open-source, AI-powered support center for your community and customers.

In SeaTicket, you can manage multiple support projects for different products. Each project includes the following features:

* A support portal equipped with AI chat, a landing page, and issue reporting.
* Connect email, GitHub, Discord, and other channels to the same project, unifying multi-channel support with a single knowledge base.
* Integrate websites, Notion, and other document systems as additional knowledge bases.
* A built-in AI agent to help you resolve support issues efficiently.


## What’s special about SeaTicket

* Quickly set up a support portal with AI chat for your project.
* SeaTicket excels at resolving support issues across multiple channels, such as GitHub, Discord, and email.
* SeaTicket’s agent monitors new issues and events to proactively suggest actions for them.


## Project search and record APIs

- Use `POST /api/v1/projects/<project_uuid>/search/` with a login session or user API token. The URL now supplies the project UUID instead of the request body. This replaces `POST /api/v1/search/`.
- Use `POST /api/v1/project/search/` with `Authorization: Token <project_api_token>`. The token selects the project. This replaces `POST /api/v1/via-project-token/search/`.

Both endpoints retain their keyword and semantic search behavior, source and date filters, and existing result format.

With a project token, use `connection_id` or `name` and `type` to identify a connection:

- `GET /api/v1/project/connection-details/?connection_id=83&view_id=0000` reads records from a view.
- `GET /api/v1/project/connection-row-details/?connection_id=83&record_id=9601` reads a record. Use the search hit's `_id` as `record_id` or `_pk`, not both. Site callers that previously supplied only `url` must now pass a record ID; the response includes the stored URL and page content.

## History

SeaTicket was developed by the team behind Seafile, following years of experience building open-source cloud storage software and supporting a global user community.

From that experience, we consistently ran into the same problems:

* No single tool to aggregate support questions, issue reports, and product feedback from multiple channels.
* The same questions repeated across different platforms with no way to automate responses.
* Complex issues requiring significant investigation time, with solutions never captured for future use.
* Important feedback getting lost among general support questions, leaving many inquiries unanswered.

In response to these challenges, we created SeaTicket, an AI-powered support center for our community and customers.


