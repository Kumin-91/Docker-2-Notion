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

        TEST_IMAGE = 'python:3.14-trixie'
        TEST_REQUIREMENTS = 'requirements-dev.txt'
        MYPY_TARGETS = 'main.py src config'

        NOTION_API_KEY_CREDENTIAL_ID = 'NOTION_API_KEY'
    }

    stages {
        stage('Test') {
            steps {
                sh '''
                    test_container=$(docker create \
                        --env TEST_REQUIREMENTS --env MYPY_TARGETS \
                        --workdir /workspace \
                        "$TEST_IMAGE" /bin/sh -ec '
                            python -m venv .venv
                            . .venv/bin/activate
                            pip install --no-cache-dir -r "$TEST_REQUIREMENTS"
                            pytest
                            set -f
                            # MYPY_TARGETS is a space-separated list of paths.
                            # shellcheck disable=SC2086
                            mypy $MYPY_TARGETS
                        ')
                    trap 'docker rm -f "$test_container" >/dev/null || true' EXIT
                    trap 'exit 130' INT
                    trap 'exit 143' TERM

                    docker cp . "$test_container:/workspace/"
                    docker start --attach "$test_container"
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
