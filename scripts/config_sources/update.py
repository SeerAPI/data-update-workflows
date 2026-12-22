import argparse
import asyncio
import hashlib
import os
import random
import zlib
from abc import ABC, abstractmethod
from itertools import chain
from pathlib import Path
from typing import Any, Literal, TypeVar

import httpx
import xmltodict
from typing_extensions import override

from scripts._common import (
    DataRepoManager,
    get_current_time_str,
    retry_call,
    write_to_github_output,
)
from scripts.config_sources._download_github_directory import (
    DownloadTask,
    build_client,
    collect_directory_tasks,
)
from scripts.config_sources._swf_handle import (
    AMF3Reader,
    extract_binary_data,
    extract_swf_data,
)

HTML5_BASE_URL = "https://seerh5.61.com"
HTML5_VERSION_CHECK_URL = (
    f"{HTML5_BASE_URL}/version/version.json?t={random.uniform(0.01, 0.09)}"
)
UNITY_VERSION_CHECK_URL = "https://raw.githubusercontent.com/SeerAPI/seer-unity-assets/refs/heads/main/package-manifests/ConfigPackage.json"
CLOTH_POS_RAW_URL = "https://raw.githubusercontent.com/SeerAPI/seer-unity-assets/refs/heads/main/newseer/assets/art/ui/assets/item/cloth/prev/config.json"
CLOTH_POS_DEST_FILENAME = "clothPos.json"


def get_file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def handle_item_xml_info(data: list[dict]) -> dict:
    result = {}
    for obj in data:
        cat_obj = obj["catObj"]
        cat_id = cat_obj["ID"]
        if cat_id not in result:
            cat_obj["item"] = []
            result[cat_id] = cat_obj

        item: Any = obj["itemObj"]
        item["CatID"] = cat_id
        cat_obj["item"].append(item)

    return {"root": add_at_prefix_to_keys({"items": list(result.values())})}


def handle_gold_product_xml_info(data: list[dict]) -> dict:
    def _delete_class(obj: dict) -> dict:
        obj.pop("__class__")
        return obj

    return {
        "root": add_at_prefix_to_keys({"item": [_delete_class(obj) for obj in data]})
    }


def handle_skill_xml_info(data: list[dict]) -> dict:
    return {"root": add_at_prefix_to_keys({"item": data})}


AMF3_DATA_HANDLERS = {
    "com.robot.core.config.xml.ItemXMLInfo_xmlClass": handle_item_xml_info,
    "com.robot.core.config.xml.GoldProductXMLInfo_xmlClass": handle_gold_product_xml_info,
    "com.robot.core.config.xml.SkillXMLInfo_xmlClass": handle_skill_xml_info,
}

T = TypeVar("T", bound=dict[str, Any] | list[Any] | Any)


def add_at_prefix_to_keys(data: T) -> T:
    """为字典及嵌套字典中所有的 key 添加@前缀，除非值是列表（但是为列表中的字典添加@前缀）"""
    if isinstance(data, dict):
        result = {}
        for key, value in data.items():
            # 为 key 添加@前缀
            new_key = f"@{key}"

            if isinstance(value, list):
                # 如果值是列表，递归处理列表中的每个元素
                result[key] = [add_at_prefix_to_keys(item) for item in value]
            elif isinstance(value, dict):
                # 如果值是字典，递归处理
                result[new_key] = add_at_prefix_to_keys(value)
            else:
                # 其他类型直接赋值
                result[new_key] = value
        return result  # type: ignore
    elif isinstance(data, list):
        # 如果是列表，递归处理每个元素
        return [add_at_prefix_to_keys(item) for item in data]  # type: ignore
    else:
        # 其他类型直接返回
        return data


def dict_to_xml(data: dict) -> str:
    return xmltodict.unparse(data, pretty=True, full_document=False)


class Platform(ABC):
    VERSION_FILE_NAME = ".version"

    def __init__(self, work_dir: Path) -> None:
        super().__init__()
        self.work_dir = work_dir
        self.version_file_path = work_dir / self.VERSION_FILE_NAME
        self.work_dir.mkdir(parents=True, exist_ok=True)

    @abstractmethod
    def get_remote_version(self) -> str:
        pass

    @abstractmethod
    async def get_configs(self) -> None:
        pass

    def get_local_version(self) -> str:
        if not self.version_file_path.exists():
            raise FileNotFoundError(f"{self.version_file_path} 不存在")
        return self.version_file_path.read_text().strip()

    def save_remote_version(self) -> None:
        self.version_file_path.write_text(self.get_remote_version())

    def check_update(self) -> bool:
        try:
            local_version = self.get_local_version()
        except FileNotFoundError:
            return True
        return local_version != self.get_remote_version()


class Flash(Platform):
    @staticmethod
    def extract_configs_from_swf(swf: bytes) -> dict[str, bytes]:
        decompressed = zlib.decompress(swf[7:])
        swf_data = extract_swf_data(decompressed)
        return extract_binary_data(swf_data)

    def _get_coredll_swf(self) -> bytes:
        response = retry_call(
            httpx.get,
            url="https://seer.61.com/dll/RobotCoreDLL.swf",
            params={"t": random.uniform(0.01, 0.09)},
            max_retries=3,
        )
        response.raise_for_status()
        return response.content

    def _get_prexml_swf(self) -> bytes:
        response = retry_call(
            httpx.get,
            url="https://seer.61.com/resource/xml/prexml.swf",
            params={"t": random.uniform(0.01, 0.09)},
            max_retries=3,
        )
        response.raise_for_status()
        return response.content

    @override
    def get_remote_version(self) -> str:
        coredll_swf = self._get_coredll_swf()
        prexml_swf = self._get_prexml_swf()
        file_hashs = coredll_swf + prexml_swf
        return get_file_hash(file_hashs)

    def get_coredll_configs(self) -> None:
        import re

        swf = self._get_coredll_swf()
        swf_configs = self.extract_configs_from_swf(swf)
        for key, value in swf_configs.items():
            if value[:2] == b"\x78\xda":
                print(f"识别到压缩数据 {key}，解压中...")
                value = zlib.decompress(value)
                value = AMF3Reader(value).read_object()
                if handler := AMF3_DATA_HANDLERS.get(key):
                    value = handler(value)
                value = dict_to_xml(value)
                value = value.encode("utf-8")
            filename = re.sub(
                r"(_?(xmlclass|xmlcls)|com.robot.core.)", "", key, flags=re.IGNORECASE
            )
            filename = filename.strip("_")
            Path(f"{self.work_dir}/{filename}.xml").write_bytes(value)

    def get_prexml_configs(self) -> None:
        import io
        import zipfile

        swf = self._get_prexml_swf()
        prexml_dir = Path(self.work_dir) / "prexml"
        prexml_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(swf)) as zip_file:
            for file_info in zip_file.infolist():
                xml_data = zip_file.read(file_info)
                filename = prexml_dir / file_info.filename
                filename.write_bytes(xml_data)

    @override
    async def get_configs(self) -> None:
        self.get_coredll_configs()
        self.get_prexml_configs()


async def download_data_async(
    tasks: list[DownloadTask],
    output_dir: Path = Path("."),
    max_concurrency: int = 20,
    max_retries: int = 2,
    **client_kwargs: Any,
) -> None:
    async with (
        asyncio.Semaphore(max_concurrency),
        httpx.AsyncClient(**client_kwargs) as client,
    ):
        for url, filename in tasks:
            file_path = output_dir / filename
            file_path.parent.mkdir(parents=True, exist_ok=True)
            attempt = 0
            backoff_seconds = 0.5
            while True:
                try:
                    response = await client.get(url)
                    response.raise_for_status()
                    file_path.write_bytes(response.content)
                    break
                except httpx.HTTPStatusError as e:
                    print(f"{url} 下载失败，状态码：{e.response.status_code}")
                    break
                except httpx.HTTPError as e:
                    attempt += 1
                    if attempt > max_retries:
                        raise e
                    await asyncio.sleep(backoff_seconds)
                    backoff_seconds *= 2

    print(f"下载完成：{output_dir}, 共下载 {len(tasks)} 个文件")


class HTML5(Platform):
    def get_version_json(self) -> dict[str, Any]:
        response = httpx.get(url=HTML5_VERSION_CHECK_URL)
        response.raise_for_status()
        return response.json()

    @override
    def get_remote_version(self) -> str:
        return str(self.get_version_json()["version"])

    @override
    async def get_configs(self) -> None:
        def build_tasks(
            tree: dict[str, Any], path_parts: list[str]
        ) -> list[DownloadTask]:
            tasks_local: list[DownloadTask] = []
            for key, value in tree.items():
                if isinstance(value, dict):
                    tasks_local.extend(build_tasks(value, path_parts + [key]))
                elif isinstance(value, str):
                    effective_dirs = path_parts[1:] if len(path_parts) > 1 else []
                    path = (
                        "/".join(chain(effective_dirs, [value]))
                        if effective_dirs
                        else value
                    )
                    url = httpx.URL(f"{HTML5_BASE_URL}/{path}")
                    filename = Path(path).with_name(key)
                    filename = filename.relative_to("resource", "config")
                    tasks_local.append(DownloadTask(url, filename))

            return tasks_local

        version_json = self.get_version_json()
        tasks = build_tasks(
            version_json["files"]["resource"]["config"], ["files", "resource", "config"]
        )
        await download_data_async(tasks, output_dir=self.work_dir)


ParserVersion = Literal["v1", "v2"]


class Unity(Platform):
    def __init__(
        self,
        work_dir: Path,
        *,
        parser_version: ParserVersion = "v1",
    ) -> None:
        super().__init__(work_dir)
        self.parser_version = parser_version

    @override
    def get_remote_version(self) -> str:
        response = httpx.get(url=UNITY_VERSION_CHECK_URL)
        response.raise_for_status()
        return response.json()["version"]

    def _run_parsers(self, source_dir: Path) -> None:
        if self.parser_version == "v2":
            from seer_config_parser import import_parser_classes, run_all_parser

            parsers = import_parser_classes()
            run_all_parser(
                parsers,
                source_dir=source_dir,
                output_dir=self.work_dir,
            )
        else:
            from solaris import parse

            parsers = parse.import_parser_classes()
            parse.run_all_parser(
                parsers,
                source_dir=source_dir,
                output_dir=self.work_dir,
            )

    @override
    async def get_configs(self) -> None:
        temp_dir = Path("unity_temp")
        temp_dir.mkdir(parents=True, exist_ok=True)
        with build_client(os.getenv("GITHUB_TOKEN")) as client:
            tasks = collect_directory_tasks(
                client=client,
                owner="SeerAPI",
                repo="seer-unity-assets",
                path="newseer/assets/game/configs/bytes",
                root_path="newseer/assets/game/configs/bytes",
                ref="main",
            )
        await download_data_async(tasks, output_dir=temp_dir)
        print(f"开始解析 {temp_dir} 中的文件 (parser={self.parser_version})")
        self._run_parsers(temp_dir)

        # 导入装备位置配置（已是合法 JSON，原样复制，无需 parser 解析）
        self._import_cloth_pos()

    def _import_cloth_pos(self) -> None:
        """从 seer-unity-assets 导入装备位置配置到 unity/clothPos.json"""
        response = retry_call(
            httpx.get,
            url=CLOTH_POS_RAW_URL,
            max_retries=3,
        )
        response.raise_for_status()
        dest = self.work_dir / CLOTH_POS_DEST_FILENAME
        dest.write_bytes(response.content)
        print(f"✅ 已导入装备位置配置: {dest}")


async def run(*, force: bool = False, parser_version: ParserVersion = "v1") -> None:
    manager = DataRepoManager.from_checkout(".")
    platforms: list[tuple[str, Platform]] = [
        ("flash", Flash(Path("flash"))),
        ("html5", HTML5(Path("html5"))),
        ("unity", Unity(Path("unity"), parser_version=parser_version)),
    ]
    committed = False
    for name, platform in platforms:
        try:
            print(f"当前版本：{platform.get_local_version()}")
        except FileNotFoundError:
            print(f"{platform.work_dir} 不存在")

        remote_version = platform.get_remote_version()
        if not platform.check_update() and not force:
            print(f"{platform.work_dir} 已是最新版本")
            continue

        print(f"{platform.work_dir} 更新中...")
        await platform.get_configs()
        platform.save_remote_version()
        if manager.commit(
            f"{name}: Update to {remote_version} | Time: {get_current_time_str()}",
            files=[str(platform.work_dir)],
        ):
            committed = True

    if committed and manager.push():
        write_to_github_output("has_update", "true")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="更新 config-sources 仓库配置")
    parser.add_argument(
        "--force",
        action="store_true",
        help="强制更新所有平台配置",
    )
    parser.add_argument(
        "--parser",
        choices=("v1", "v2"),
        default="v1",
        help="Unity 配置解析后端：v1 使用 solaris.parse，v2 使用 seer-config-parser",
    )
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    asyncio.run(run(force=args.force, parser_version=args.parser))
