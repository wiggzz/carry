locals {
  task_image_retention_subjects = {
    preview = "${var.github_oidc_subject_prefix}:ref:refs/heads/main"
    apply   = "${var.github_oidc_subject_prefix}:environment:swe-bench-image-prune"
  }
}

data "aws_iam_policy_document" "task_image_retention_assume" {
  for_each = local.task_image_retention_subjects

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [var.github_oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = [each.value]
    }
  }
}

resource "aws_iam_role" "task_image_retention" {
  for_each = local.task_image_retention_subjects

  name_prefix        = "${local.name_prefix}-image-${each.key}-"
  assume_role_policy = data.aws_iam_policy_document.task_image_retention_assume[each.key].json
  tags               = local.common_tags
}

data "aws_iam_policy_document" "task_image_retention" {
  for_each = local.task_image_retention_subjects

  statement {
    actions   = concat(["ecr-public:DescribeImages"], each.key == "apply" ? ["ecr-public:BatchDeleteImage"] : [])
    resources = [aws_ecrpublic_repository.task_images.arn]
  }

  dynamic "statement" {
    for_each = each.key == "apply" ? [var.aws_region] : []
    content {
      # DescribeInstances is not resource-scoped. Restrict it to the worker region.
      actions   = ["ec2:DescribeInstances"]
      resources = ["*"]

      condition {
        test     = "StringEquals"
        variable = "aws:RequestedRegion"
        values   = [statement.value]
      }
    }
  }
}

resource "aws_iam_role_policy" "task_image_retention" {
  for_each = local.task_image_retention_subjects

  name   = "task-image-retention"
  role   = aws_iam_role.task_image_retention[each.key].id
  policy = data.aws_iam_policy_document.task_image_retention[each.key].json
}

output "task_image_retention_role_arns" {
  description = "Separate GitHub Actions roles for read-only public ECR retention preview and approved deletion."
  value       = { for mode, role in aws_iam_role.task_image_retention : mode => role.arn }
}
