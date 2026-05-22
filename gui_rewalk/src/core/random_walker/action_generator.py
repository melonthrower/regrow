# Copyright (c) 2025 Bytedance Ltd. and/or its affiliates
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import random
import string

def get_random_element(ui_elements, logits):
    # 若 ui_elements 元素数量少于 10 个，全量选取
    if len(ui_elements) < 10:
        ui_bboxes = ui_elements
    else:
        ui_bboxes = random.sample(ui_elements, min(10, len(ui_elements)))
    return ui_bboxes