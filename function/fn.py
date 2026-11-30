"""A Crossplane composition function to enforce Naming convention adoption.

This function loads environment data and mutates all resources of a composition
to have a proper name, labels and (optionally) tags.
"""

import asyncio
import dataclasses
import datetime as dt
import functools
from copy import deepcopy

import caseconverter
import grpc
from crossplane.function import logging, resource, response
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1
from google.protobuf import message
from google.protobuf import struct_pb2 as structpb

import function.constants as c

# Case conversion is slow. Its inputs are keys written by composition authors (name template
# fields, prefixed annotation keys, envToLabel keys), never user-supplied values, so a small
# bounded cache gets a high hit rate.
camelcase = functools.lru_cache(maxsize=1024)(caseconverter.camelcase)
kebabcase = functools.lru_cache(maxsize=1024)(caseconverter.kebabcase)


def _dot_notation_to_struct_field(
    struct: structpb.Struct,
    path: str,
) -> structpb.Struct | None:
    """Get a reference to a field from a Struct using dot notation.

    It does not return the field contents, but the struct reference to it.
    """
    first, _, rest = path.partition(".")
    if rest and (first in struct):
        return _dot_notation_to_struct_field(struct[first], rest)
    elif first in struct:
        return struct


def _dot_notation_to_struct_field_create_if_not_existing(
    struct: structpb.Struct,
    path: str,
    constructor: dict | str,
) -> structpb.Struct:
    """Get a reference to a field from a Struct using dot notation.

    If the field does not exist, it will be created based on the constructor.
    It does not return the field contents, but the struct reference to it.
    """
    res = _dot_notation_to_struct_field(struct, path)
    if not res:
        # Create the field if it does not exist
        first, _, rest = path.partition(".")
        if first not in struct:
            if "." in rest:
                struct.update({first: resource.struct_to_dict({rest.split(".")[0]: {}})})
            elif rest:
                struct.update({first: {rest: constructor}})
            else:
                struct.update({first: constructor})
                return struct[first] if isinstance(constructor, dict) else struct
            return struct[first]
        return _dot_notation_to_struct_field_create_if_not_existing(
            struct[first],
            rest,
            constructor=constructor,
        )
    return res


def _get_resource_kind_and_name(res: structpb.Struct) -> tuple[str | None, str | None]:
    """Get the kind and name of a resource."""
    kind = res["kind"] if "kind" in res else None
    name = res["metadata"]["name"] if "metadata" in res and "name" in res["metadata"] else None
    return kind, name


def _get_struct_field_using_dot_notation(
    struct: structpb.Struct, path: str
) -> tuple[str, str] | None:
    """Get a field from a Struct using dot notation.

    Returns a tuple of (field_key, field_value) or None if not found.
    """
    ref = _dot_notation_to_struct_field(struct, path)
    sub_path = path.rsplit(".", maxsplit=1)[-1]
    if ref and sub_path in ref:
        f = ref[sub_path]
        if f:
            return (sub_path, str(f))
    return None


def _to_rfc952_name(
    name: str, max_length=c.MAX_NAME_LENGTH, replace_if_not_valid="-", valid_chars=(".", "-")
) -> str:
    """Ensure that a name is RFC 952 compliant.

    That is, it only contains alphanumeric characters and hyphens. RFC952 restrictions about the
    length are optional here, since RFC 1123 is less restrictive than RFC 952 in that regard.
    When a character is not valid, it is replaced with a hyphen.
    """
    sanitized = "".join(
        char if (char.isalnum() or char in valid_chars) else replace_if_not_valid for char in name
    )
    return sanitized.strip(replace_if_not_valid)[:max_length]


@dataclasses.dataclass(frozen=True, slots=True)
class ProviderSpec:
    """Configuration for a provider name mutation target."""

    annotation_toggle: str
    annotation_override: str
    annotation_name_field: str
    provider_key: str


FORPROVIDER_SPEC = ProviderSpec(
    annotation_toggle=c.ANNOTATION_INCLUDE_FORPROVIDER_NAME,
    annotation_override=c.ANNOTATION_FORPROVIDER_NAMEOVERRIDE,
    annotation_name_field=c.ANNOTATION_FORPROVIDER_NAME_FIELD,
    provider_key="forProvider",
)

INITPROVIDER_SPEC = ProviderSpec(
    annotation_toggle=c.ANNOTATION_INCLUDE_INITPROVIDER_NAME,
    annotation_override=c.ANNOTATION_INITPROVIDER_NAMEOVERRIDE,
    annotation_name_field=c.ANNOTATION_INITPROVIDER_NAME_FIELD,
    provider_key="initProvider",
)


@dataclasses.dataclass(frozen=True, slots=True)
class RequestConfig:
    """Settings read from a single RunFunctionRequest.

    The SDK serves every request with one Runner instance, and requests run concurrently
    on the same event loop. Keeping these on the Runner would let a request see the input
    of another composition reconciled at the same time.
    """

    input: dict
    environment: dict
    annotation_prefix: str
    label_prefix: str
    kebab_cased_labels_and_tags: bool
    env_to_label: tuple[str, ...]


class Resource:
    """Resource is a wrapper around a resource with a resource-specific environment."""

    def __init__(self, config: RequestConfig, name: str, res: structpb.Struct):
        """Create a new Resource."""
        self.config = config
        self.environment = deepcopy(config.environment)
        if "metadata" in res:
            self.metadata = resource.struct_to_dict(res["metadata"])
        else:
            self.metadata = {}
        self.ref = name
        self.resource = res


class Runner(grpcv1.FunctionRunnerService):
    """A Runner handles gRPC RunFunctionRequests."""

    def __init__(self):
        """Create a new FunctionRunner."""
        self.log = logging.get_logger()
        self.log.info("Starting function-naming-convention")

    @staticmethod
    def _check_if_true(data: dict, name: str, *, default: bool = False) -> bool:
        """Check if an item from a dictionary is true-ish.

        See YAML 1.1 spec for booleans: https://yaml.org/type/bool.html.
        """
        return str(data.get(name, default)).lower() in {
            "on",
            "true",
            "y",
            "yes",
        }

    @staticmethod
    def _format_name_prefix(
        environment: dict,
        name_prefix_items: list[str],
        separator: str,
    ) -> str:
        """Format the name prefix using the resource environment."""
        env = dict(environment)  # Only top-level keys are added below
        # First check if any of the name_prefix_items keys are in dot notation
        for item in filter(lambda i: "." in i, name_prefix_items):
            result = _get_struct_field_using_dot_notation(env, item)
            if result:
                _, value = result
                if value:
                    env[camelcase(item)] = value
        formatted_items = []
        for item in name_prefix_items:
            key = camelcase(item)
            if key not in env and item in env:
                key = item  # fall back to the item as written (e.g. snake_case contexts)
            if key not in env:
                # Fail if any of the items is missing in order not to have a resource recreated
                # in case the environment changes
                looked_up = f"'{key}'" if key == item else f"'{key}' or '{item}'"
                msg = f"Failed to render name prefix from environment; missing key {looked_up}"
                raise message.EncodeError(msg)
            formatted_items.append(env[key])
        return separator.join(formatted_items)

    @staticmethod
    def _sanitize_label(name: str, *, kebab_case: bool) -> str:
        """Sanitize a label key to be RFC 1123 compliant.

        Valid label keys have two segments: an optional prefix and name, separated by a slash (/).
        The name segment is required and must be 63 characters or less, beginning and ending with an
        alphanumeric character ([a-z0-9A-Z]) with dashes (-), underscores (_), dots (.), and
        alphanumerics between.

        The prefix is optional. If specified, the prefix must be a DNS subdomain: a series of DNS
        names separated by dots (.), not longer than 253 characters in total,
        followed by a slash (/).

        Optionally it enforces kebab-case for the name segment.
        """
        prefix = ""
        if "/" in name:
            prefix, name = name.split("/", 1)
            # Truncate prefix if larger than 253 - 1 (for the slash) - 63 (for the name)
            max_prefix_length = c.MAX_PREFIXED_NAME_LENGTH - 1 - c.MAX_NAME_LENGTH
            prefix = _to_rfc952_name(prefix, max_length=max_prefix_length, valid_chars=("."))
        name = _to_rfc952_name(
            kebabcase(name) if kebab_case else name,
            valid_chars=("-") if kebab_case else ("-", "_", "."),
        )
        return prefix + "/" + name if prefix else name

    @staticmethod
    def _sanitized_name(name: str, max_length: int = c.MAX_NAME_LENGTH) -> str:
        """Sanitize a name to be lowercase RFC 1123 subdomain compliant."""
        return _to_rfc952_name(name, max_length=max_length, valid_chars=("-", ".")).lower()

    async def _cleanup_fn_specific_annotations(
        self,
        res: Resource,
    ) -> None:
        """Cleanup function-specific annotations.

        The function-specific annotations will be removed from the metadata,
        so the ending resource does not include them.
        """
        try:
            metadata = deepcopy(res.metadata)
            for annotation in res.metadata.get("annotations", {}):
                if annotation.startswith(res.config.annotation_prefix):
                    metadata["annotations"].pop(annotation)
            res.metadata = metadata
        except Exception as exc:
            self.log.error(f"Failed to cleanup annotations: {exc!r}")

    @staticmethod
    def _get_from_annotation_or_input(
        res: Resource, annotation_field: str, input_field: str, default: str = ""
    ) -> str:
        """Get a value from a Resource annotation or input if not present.

        Function inputs can be of two types, global and per resource. How those are read,
        ordered from highest to lowest precedence:
        - Resource annotation (resource-specific)
        - The Function input (global to all resources)
        - Fallback (function) default

        That is, if a resource sets a specific format for the name, it will be used.
        Otherwise, the global format will be used.
        """
        annotations = res.metadata.get("annotations", {})
        return annotations.get(annotation_field, res.config.input.get(input_field, default))

    @staticmethod
    def _parse_annotations(res: Resource) -> None:
        """Get input from function-specific annotations."""
        for annotation, val in res.metadata.get("annotations", {}).items():
            if annotation.startswith(res.config.annotation_prefix):
                a = annotation[len(res.config.annotation_prefix) :]
                # Update internal environment too
                res.environment[camelcase(a)] = val

    def _resolve_tags_field(self, res: Resource) -> structpb.Struct | None:
        """Resolve the target struct for tags, or None if the resource has no tags field."""
        tags_to_field = self._get_from_annotation_or_input(
            res, c.ANNOTATION_TAGS_TO_FIELD, c.INPUT_TAGS_TO_FIELD
        )
        if tags_to_field:
            ref = _dot_notation_to_struct_field_create_if_not_existing(
                res.resource, tags_to_field, {}
            )
            leaf_key = tags_to_field.rsplit(".", maxsplit=1)[-1]
            return ref[leaf_key]
        if (
            "spec" in res.resource
            and "forProvider" in res.resource["spec"]
            and "tags" in res.resource["spec"]["forProvider"]
        ):
            return res.resource["spec"]["forProvider"]["tags"]
        return None

    def get_name(
        self,
        res: Resource,
        name: str | None,
    ) -> str:
        """Get the name for the resource as per the naming convention."""
        if not name:  # If name is not set, Crossplane will autogenerate it
            return name
        annotations = res.metadata.get("annotations", {})
        # Name prefix items and separator can be set from different sources.
        # The items are looked up in camelCase (e.g. `namePrefix`, `name-prefix` and `name_prefix`
        # are equivalent), falling back to the item as written for snake_case contexts.
        name_items_separator = self._get_from_annotation_or_input(
            res,
            c.ANNOTATION_NAME_TEMPLATE_SEPARATOR,
            c.INPUT_TEMPLATE_ITEMS_SEPARATOR,
            default=c.DEFAULT_NAME_TEMPLATE_SEPARATOR,
        )
        if name_items_separator not in c.ALLOWED_TEMPLATE_SEPARATORS:
            self.log.warning(
                f"Invalid separator '{name_items_separator}' for {res.ref}, "
                f"falling back to '{c.DEFAULT_NAME_TEMPLATE_SEPARATOR}'"
            )
            name_items_separator = c.DEFAULT_NAME_TEMPLATE_SEPARATOR
        fallback_name_items = res.config.input.get(c.INPUT_NAME_TEMPLATE, [])
        name_prefix_items = annotations.get(c.ANNOTATION_NAME_TEMPLATE, None)
        if name_prefix_items:
            name_prefix_items = name_prefix_items.split(name_items_separator)
        else:
            name_prefix_items = fallback_name_items

        name_prefix = self._format_name_prefix(
            res.environment, name_prefix_items, name_items_separator
        )
        return name_prefix + name_items_separator + name

    def get_labels(self, res: Resource) -> tuple[dict, set[str]]:
        """Get the labels for the resource as per the naming convention.

        Returns a tuple of (all_labels, function_generated_keys) where
        function_generated_keys is the set of label keys added by ENV_TO_LABEL.
        """
        labels = res.metadata.get("labels", {})
        function_generated_keys: set[str] = set()
        # Update the metadata labels with the environment variables and ensure
        # that the label name is RFC 1123 compliant.
        # The list of which environment variables are mapped comes from the
        # c.INPUT_ENV_TO_LABEL field in the function input.
        self.log.debug("Mutating labels")
        for label in res.config.env_to_label:
            result = _get_struct_field_using_dot_notation(res.environment, label)
            if not result:
                self.log.debug(f"'{label}' not found in the context, skipping label mapping")
                continue
            key, value = result
            self.log.debug(f"Mapping env var '{label}' to label with value '{value}'")
            if value:
                label_key = self._sanitize_label(
                    f"{res.config.label_prefix}{key}",
                    kebab_case=res.config.kebab_cased_labels_and_tags,
                )
                labels[label_key] = _to_rfc952_name(value, valid_chars=("-", "_", "."))
                function_generated_keys.add(label_key)
        return labels, function_generated_keys

    async def mutate_external_name(self, res: Resource, new_name: str) -> None:
        """Conditionally set the external-name annotation for the resource."""
        try:
            annotations = res.metadata.get("annotations", {})
            if self._check_if_true(annotations, c.ANNOTATION_INCLUDE_EXTERNAL_NAME) and new_name:
                annotations.setdefault(
                    "crossplane.io/external-name",
                    new_name,
                )
                self.log.debug(f"Set external-name annotation to {new_name} for {res.ref}")
                res.metadata["annotations"] = annotations
        except Exception as exc:
            msg = f"Failed to set external-name annotation for {res.ref}: {exc!r}"
            raise message.EncodeError(msg) from exc

    async def _mutate_provider_name(
        self,
        res: Resource,
        new_name: str,
        config: ProviderSpec,
    ) -> None:
        """Conditionally mutate the spec.<provider_key>.name for the resource."""
        annotations = res.metadata.get("annotations", {})
        name_field = annotations.get(config.annotation_name_field, "name")
        if not (
            self._check_if_true(annotations, config.annotation_toggle)
            and "spec" in res.resource
            and config.provider_key in res.resource["spec"]
        ):
            return
        self.log.debug(f"Mutating {config.provider_key}.{name_field} for {res.ref}")
        leaf_field = name_field.split(".")[-1]
        try:
            field_reference = _dot_notation_to_struct_field_create_if_not_existing(
                res.resource["spec"][config.provider_key],
                name_field,
                constructor="",
            )
            if (
                self._check_if_true(annotations, config.annotation_override)
                or not field_reference[leaf_field]
            ):
                field_reference[leaf_field] = new_name
            else:
                field_reference[leaf_field] = self.get_name(
                    res=res,
                    name=field_reference[leaf_field],
                )
        except Exception as exc:
            msg = f"Failed to mutate {config.provider_key}.{name_field} for {res.ref}: {exc!r}"
            raise message.EncodeError(msg) from exc

    async def mutate_forprovider_name(self, res: Resource, new_name: str) -> None:
        """Conditionally mutate the spec.forProvider.name for the resource."""
        await self._mutate_provider_name(res, new_name, FORPROVIDER_SPEC)

    async def mutate_initprovider_name(self, res: Resource, new_name: str) -> None:
        """Conditionally mutate the spec.initProvider.name for the resource."""
        await self._mutate_provider_name(res, new_name, INITPROVIDER_SPEC)

    async def mutate_metadata(
        self,
        res: Resource,
        *,
        skip_name_modification: bool,
    ) -> str:
        """Modify the name and labels for the resource.

        Name is rendered according to {ANNOTATION,INPUT}_NAME_TEMPLATE.
        It will omit any missing value. If original name is not set, it will
        remain like that (Crossplane autogenerates the name).
        Metadata annotations may contain custom field variables starting
        with a given prefix. Both camelCase and kebab-case are supported.
        """
        self._parse_annotations(res)
        current_name = new_name = res.metadata.get("name", "")
        new_labels, _ = self.get_labels(res)
        if new_labels.keys() != res.metadata.get("labels", {}).keys():
            self.log.debug(f"Mutating labels to {new_labels}")
            res.metadata["labels"] = new_labels
        if not skip_name_modification:
            new_name = self.get_name(
                res=res,
                name=current_name,
            )
            annotations = res.metadata.get("annotations", {})
            restrict = self._check_if_true(
                annotations,
                c.ANNOTATION_RESTRICT_RFC1123_NAME_LENGTH,
                default=res.config.input.get(c.INPUT_RESTRICT_RFC1123_NAME_LENGTH, False),
            )
            max_length = c.MAX_NAME_LENGTH if restrict else c.MAX_PREFIXED_NAME_LENGTH
            full_sanitized_name = self._sanitized_name(
                new_name, max_length=len(new_name) if new_name else 0
            )
            if len(full_sanitized_name) > max_length:
                crop = self._check_if_true(
                    annotations,
                    c.ANNOTATION_CROP_ON_NAME_TOO_LONG,
                    default=res.config.input.get(c.INPUT_CROP_ON_NAME_TOO_LONG, False),
                )
                if not crop:
                    msg = (
                        f"Mutated name '{full_sanitized_name}' for resource {res.ref} "
                        f"exceeds the maximum length of {max_length} characters "
                        f"(got {len(full_sanitized_name)})"
                    )
                    raise message.EncodeError(msg)
            new_metadata_name = full_sanitized_name[:max_length].rstrip("-")
            if new_metadata_name != current_name:
                self.log.debug(f"Mutating name to {new_metadata_name}")
                res.metadata["name"] = new_metadata_name
        return new_name

    async def mutate_resource(
        self,
        res: Resource,
    ) -> structpb.Struct:
        """Mutate the resource to adhere the Naming convention."""
        for mapped_value in res.config.input.get(c.INPUT_MAPPED_VALUES, []):
            result = _get_struct_field_using_dot_notation(res.resource, mapped_value["from"])
            if not result:
                self.log.debug(
                    f"'{mapped_value['from']}' not found in the resource, skipping mapped value"
                )
                continue
            _, v = result
            if v:
                try:
                    value = mapped_value["map"][v]
                except KeyError:
                    fallback_mapped_value = mapped_value.get(
                        "fallback",
                        c.DEFAULT_MAPPED_VALUE,
                    )
                    mapped_value_field_max_length = mapped_value.get(
                        "maxLength",
                        c.DEFAULT_MAPPED_VALUE_MAX_LENGTH,
                    )
                    value = (
                        fallback_mapped_value
                        if len(v) > mapped_value_field_max_length
                        else v.lower()
                    )
                    self.log.debug(
                        f"No mapped value {v} from {mapped_value['from']}, falling back to {value}"
                    )
                res.environment[mapped_value["to"]] = str(value).lower()
        await self.run_mutations(res)
        await self._cleanup_fn_specific_annotations(res)
        # Finally dump the metadata back to the resource
        res.resource["metadata"] = resource.dict_to_struct(res.metadata)
        return res.resource

    async def mutate_tags(self, res: Resource, new_name: str) -> None:
        """Conditionally mutate the tags for the resource.

        Tags are set according to multiple sources, in order of precedence (last will override):
          - We first inject the tags from a 'tags' context field if set.
          - Then inject the tags from the function input (optional).
          - Then, we add the (mutated) 'Name' tag if configured to do so.
          - Finally, we copy over labels as tags if configured to do so.
        """
        tags = self._resolve_tags_field(res)
        if tags is None:
            self.log.debug(f"No tags field found for {res.ref}, skipping tags mutation")
            return
        self.log.debug(f"Mutating tags for {res.ref}")
        annotations = res.metadata.get("annotations", {})
        # Set tags from 'tagsField' context key if set
        tags_field = self._get_from_annotation_or_input(
            res, c.ANNOTATION_TAGS_FIELD, c.INPUT_TAGS_FIELD
        )
        if res.environment.get(tags_field):
            self.log.debug(f"Injecting tags from context key {tags_field} for {res.ref}")
            try:
                tags.update(res.environment[tags_field])
            except ValueError:
                self.log.warning(f"Failed to set tags from context key {tags_field} for {res.ref}")
        # Inject tags from function input
        input_tags = res.config.input.get(c.INPUT_TAGS, {})
        if input_tags:
            self.log.debug(f"Injecting tags from function input for {res.ref}")
            try:
                tags.update(input_tags)
            except TypeError:
                self.log.warning(f"Failed to set tags from function input for {res.ref}")
        # Add Name tag if configured to do so
        if self._check_if_true(annotations, c.ANNOTATION_INCLUDE_TAG_NAME_ANNOTATION):
            try:
                self.log.debug(f"Mutating Name tag for {res.ref}")
                tags.update({"Name": new_name})
            except ValueError:
                self.log.warning(f"Failed to set Name tag for {res.ref}")
        # Copy labels as tags if configured to do so
        if self._check_if_true(
            annotations,
            c.ANNOTATION_INCLUDE_LABELS_AS_TAGS,
            default=res.config.input.get(c.INPUT_LABELS, {}).get(c.INPUT_LABELS_AS_TAGS, False),
        ):
            labels, function_label_keys = self.get_labels(res=res)
            try:
                # Only copy labels that were generated by the function (ENV_TO_LABEL)
                self.log.debug(f"Copying labels to tags for {res.ref}")
                tags.update({k: v for k, v in labels.items() if k in function_label_keys})
            except ValueError:
                self.log.warning(f"Failed to set tags from labels for {res.ref}")

    async def process_resource(
        self,
        desired: structpb.Struct,
        parent: structpb.Struct,
        res: Resource,
    ) -> None:
        """Process a single resource."""
        if parent:
            xr_kind, xr_name = _get_resource_kind_and_name(parent)
            res.ref += f"@{xr_kind}/{xr_name}"
            self.log.debug(f"Processing resource {res.ref}")
        resource.update(
            desired,
            await self.mutate_resource(res=res),
        )

    async def read_environment(
        self, req: fnv1.RunFunctionRequest, rsp: fnv1.RunFunctionResponse
    ) -> RequestConfig | None:
        """Read Context and the Function input.

        This context is shared by all resources of a composition, so we should never alter
        the returned environment from resource annotations.

        Returns None if the context could not be read.
        """
        fn_input = resource.struct_to_dict(req.input).get("spec", {})
        context = fn_input.get(c.INPUT_CONTEXT, c.CONTEXT_KEY_ENVIRONMENT)
        self.log.debug(f"Reading context from key: '{context}'")
        try:
            if context.count("/") > 1:
                context_gv, _, context_k = context.rpartition("/")
                request_context = req.context[context_gv][context_k]
            else:
                request_context = req.context[context]
        except (KeyError, ValueError) as exc:
            msg = f"Failed to read context '{context}': {exc!r}"
            self.log.error(msg)
            response.fatal(rsp, msg)
            return None

        environment = resource.struct_to_dict(request_context)
        environment.update(fn_input.get(c.INPUT_VALUES, {}))

        a_prefix = fn_input.get(c.INPUT_ANNOTATIONS, {}).get(c.INPUT_PREFIX, c.ANNOTATION_PREFIX)
        a_separator = fn_input.get(c.INPUT_ANNOTATIONS, {}).get(
            c.INPUT_SEPARATOR, c.DEFAULT_PREFIX_SEPARATOR
        )
        l_prefix = fn_input.get(c.INPUT_LABELS, {}).get(c.INPUT_PREFIX, "")
        l_separator = fn_input.get(c.INPUT_LABELS, {}).get(
            c.INPUT_SEPARATOR, c.DEFAULT_PREFIX_SEPARATOR
        )
        return RequestConfig(
            input=fn_input,
            environment=environment,
            annotation_prefix=f"{a_prefix}{a_separator}" if a_prefix else "",
            label_prefix=f"{l_prefix}{l_separator}" if l_prefix else "",
            kebab_cased_labels_and_tags=self._check_if_true(
                fn_input, c.INPUT_KEBAB_CASE_LABELS_AND_TAGS, default=True
            ),
            env_to_label=tuple(fn_input.get(c.INPUT_ENV_TO_LABEL, [])),
        )

    async def replicate_labels(self, res: Resource) -> None:
        """Replicate labels from the resource's metadata to a given resource field."""
        field = res.metadata.get("annotations", {}).get(c.ANNOTATION_REPLICATE_LABELS_TO)
        if not field:
            return
        try:
            labels = res.metadata.get("labels", {})
            to = _dot_notation_to_struct_field_create_if_not_existing(res.resource, field, {})
            if labels and to is not None:
                to.update(labels)
        except Exception as exc:
            self.log.error(f"Failed to replicate labels to {field} for {res.ref}: {exc!r}")

    async def run_mutations(self, res: Resource) -> None:
        """Run all mutations on the resource."""
        # Skip name modification when configured to do so
        annotations = resource.struct_to_dict(res.resource.get_or_create_struct("metadata")).get(
            "annotations", {}
        )
        skip_name_modification = self._check_if_true(annotations, c.ANNOTATION_SKIP_NAME_MODIFY)
        new_name = await self.mutate_metadata(
            res=res,
            skip_name_modification=skip_name_modification,
        )
        # These never wait on I/O, so running them as tasks only adds scheduling overhead.
        await self.mutate_tags(res, new_name)
        await self.replicate_labels(res)
        await self.mutate_forprovider_name(res, new_name)
        await self.mutate_initprovider_name(res, new_name)
        await self.mutate_external_name(res, new_name)

    async def RunFunction(
        self, req: fnv1.RunFunctionRequest, context: grpc.aio.ServicerContext
    ) -> fnv1.RunFunctionResponse:
        """Run the function."""
        ttl_seconds = resource.struct_to_dict(req.input).get("spec", {}).get(c.INPUT_RESPONSE_TTL)
        if ttl_seconds is not None:
            rsp = response.to(req, ttl=dt.timedelta(seconds=int(ttl_seconds)))
        else:
            rsp = response.to(req)
        self.log.debug("Invoked function-naming-convention")

        config = await self.read_environment(req, rsp)
        if config is None:
            return rsp

        try:
            async with asyncio.TaskGroup() as tg:
                for name in req.desired.resources:
                    tg.create_task(
                        self.process_resource(
                            desired=rsp.desired.resources[name],
                            parent=req.observed.composite.resource,
                            res=Resource(
                                config=config,
                                name=name,
                                res=req.desired.resources[name].resource,
                            ),
                        )
                    )
        except* Exception as exc:
            # Every error that has to do with a resource name modification will raise an exception
            # which is handled here, so we return a proper gRPC error and stop the pipeline.
            # This way we ensure that a valid name is not modified afterwards if something goes
            # wrong or a context field is missing.
            # Thus, we treat name fields as immutable once set.
            xr_kind, xr_name = _get_resource_kind_and_name(req.observed.composite.resource)
            self.log.warning(f"Function failed to mutate resource {xr_kind}/{xr_name}: {exc!r}")
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, repr(exc))
        return rsp
