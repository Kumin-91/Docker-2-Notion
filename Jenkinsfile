pipeline {
    agent {
        label 'worker-general'
    }

    options {
        timestamps()
        disableConcurrentBuilds()
    }

    environment {
        PRJ_NAME = 'd2n'
        WEBHOOK_URL = credentials('DISCORD_METATRON')
        DOCKER_IMAGE = "${env.REGISTRY_HOST}/${PRJ_NAME}"
        DEPLOY_IMAGE = "${DOCKER_IMAGE}:build-${env.BUILD_NUMBER}"

        NOTION_API_KEY_CREDENTIAL_ID = 'NOTION_API_KEY'
    }

    stages {
        stage('Test') {
            steps {
                sh '''
                    # 0. Configure project-specific test settings.
                    TEST_IMAGE='python:3.14-trixie'
                    TEST_REQUIREMENTS='requirements-dev.txt'
                    MYPY_TARGETS='main.py src config'
                    export TEST_REQUIREMENTS MYPY_TARGETS

                    # 1. Archive the checked-out commit and set up cleanup.
                    source_archive=$(mktemp "${TMPDIR:-/tmp}/jenkins-source.XXXXXXXX")
                    test_container=''
                    cleanup() {
                        rm -f "$source_archive" || true
                        if [ -n "$test_container" ]; then
                            docker rm -f "$test_container" >/dev/null || true
                        fi
                    }
                    trap cleanup EXIT
                    trap 'exit 130' INT
                    trap 'exit 143' TERM

                    git archive --format=tar --output="$source_archive" HEAD

                    # 2. Prepare the test container.
                    test_container=$(docker create --workdir /workspace \
                        --env TEST_REQUIREMENTS --env MYPY_TARGETS "$TEST_IMAGE" /bin/sh -ec '
                            tar -xf /tmp/source.tar
                            python -m venv .venv
                            .venv/bin/pip install --no-cache-dir -r "$TEST_REQUIREMENTS"
                            .venv/bin/pytest
                            .venv/bin/mypy $MYPY_TARGETS
                        ')

                    # 3. Copy the archive and run the checks.
                    docker cp "$source_archive" "$test_container:/tmp/source.tar"
                    docker start --attach "$test_container"

                    # 4. Check the container exit code.
                    exit_code=$(docker inspect --format '{{.State.ExitCode}}' "$test_container")
                    test "$exit_code" -eq 0
                '''
            }
        }

        stage('Build Docker image') {
            steps {
                sh '''
                    docker build \
                        --build-arg BUILD_TIMESTAMP="${BUILD_TIMESTAMP:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}" \
                        --build-arg BUILD_NUMBER="${BUILD_NUMBER}" \
                        --tag "${DEPLOY_IMAGE}" \
                        .
                '''
            }
        }

        stage('Tag and push Docker image') {
            steps {
                sh '''
                    docker tag "${DEPLOY_IMAGE}" "${DOCKER_IMAGE}:latest"
                    docker push "${DEPLOY_IMAGE}"
                    docker push "${DOCKER_IMAGE}:latest"
                '''
            }
        }

        stage('Deploy via Portainer') {
            steps {
                script {
                    withCredentials([string(credentialsId: env.NOTION_API_KEY_CREDENTIAL_ID, variable: 'NOTION_API_KEY')]) {
                        portainerStack(
                            endpointId: env.PORTAINER_ENDPOINT_ID,
                            stackType: 'compose',
                            stackName: env.PRJ_NAME,
                            stackSource: 'yaml',
                            stackFileContent: readFile('docker-compose.yaml'),
                            env: """
                                |PRJ_NAME=${env.PRJ_NAME}
                                |DEPLOY_IMAGE=${env.DEPLOY_IMAGE}
                                |NOTION_API_KEY
                            """.stripMargin().trim()
                        )
                    }
                }
            }
        }
    }

    post {
        success {
            discordSend description: 'Pipeline Succeeded',
                        footer: 'Portainer Stack Deployment Request Accepted',
                        link: env.BUILD_URL,
                        result: currentBuild.currentResult,
                        title: "${env.JOB_NAME} #${BUILD_NUMBER}",
                        webhookURL: env.WEBHOOK_URL
        }
        failure {
            discordSend description: 'Pipeline Failed',
                        footer: 'Check the Jenkins Build Log',
                        link: env.BUILD_URL,
                        result: currentBuild.currentResult,
                        title: "${env.JOB_NAME} #${BUILD_NUMBER}",
                        webhookURL: env.WEBHOOK_URL
        }
    }
}
