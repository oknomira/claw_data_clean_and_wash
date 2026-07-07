<!--
 * @Author: Liu Chang liuchang@unisound.com
 * @Date: 2026-05-07 16:23:27
 * @LastEditors: Liu Chang liuchang@unisound.com
 * @LastEditTime: 2026-05-07 16:24:44
 * @Description: 
 * 
 * Copyright (c) 2026 by UNISOUND CORPORATION, All Rights Reserved. 
-->
# 适配u2claw格式数据到本项目处理流程的方案

## u2claw格式数据概况

u2claw的数据源：/kanas/nlp/liuchang/manydata/u2claw_data

u2claw数据为jsonl格式，一个典型的u2claw数据格式如下所示：

```json
{"id": 8455, "created_at": 1777796928, "user_id": 144, "model_name": "mimo-v2.5-pro", "messages": {"model": "mimo-v2.5-pro", "messages": [{"role": "system", "content": "一般来说很长的系统提示内容"}, {"role": "user", "content": [{"text": "包含框架指令的user input", "type": "text"}]}, {"role": "assistant", "content": "u2claw返回的内容", "reasoning_content": "u2claw的思考内容"}, {"role": "user", "content": [{"text": "包含框架指令的用户后续轮次的输入", "type": "text"}]}, {"role": "assistant", "content": null, "reasoning_content": "产生了工具调用的u2claw思考内容", "tool_calls": [{"id": "call62ae974abcf64f288a2e03fb", "type": "function", "function": {"name": "工具名称", "arguments": "工具参数"}}]}, {"role": "tool", "content": "工具调用返回结果", "tool_call_id": "call62ae974abcf64f288a2e03fb"}], "stream": true, "max_completion_tokens": 8192, "tools": ["标准的openai格式工具列表"], "store": false}, "response": [{"id": "6b11eecaaa7441f0b50c63958c2df43e", "object": "chat.completion.chunk", "created": 1777796924, "model": "mimo-v2.5-pro", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "", "reasoning_content": null, "tool_calls": null}, "logprobs": null, "finish_reason": null, "matched_stop": null}], "usage": null}, {"id": "6b11eecaaa7441f0b50c63958c2df43e", "choices": [{"delta": {"content": null, "role": null, "tool_calls": null, "reasoning_content": "第一个流式返回chunk的思考内容"}, "finish_reason": null, "index": 0}], "created": 1777796924, "model": "mimo-v2.5-pro", "object": "chat.completion.chunk", "usage": null}, {"id": "6b11eecaaa7441f0b50c63958c2df43e", "choices": [{"delta": {"content": null, "role": null, "tool_calls": null, "reasoning_content": "第二个流式返回chunk的思考内容"}, "finish_reason": null, "index": 0}], "created": 1777796925, "model": "mimo-v2.5-pro", "object": "chat.completion.chunk", "usage": null}, {"id": "6b11eecaaa7441f0b50c63958c2df43e", "choices": [{"delta": {"content": null, "role": null, "tool_calls": [{"index": 0, "id": "call_d83b2d724dbb43229671c0d0", "function": {"arguments": "工具调用参数", "name": "流式返回的工具调用名"}, "type": "function"}], "reasoning_content": null}, "finish_reason": null, "index": 0}], "created": 1777796928, "model": "mimo-v2.5-pro", "object": "chat.completion.chunk", "usage": null}, {"id": "6b11eecaaa7441f0b50c63958c2df43e", "object": "chat.completion.chunk", "created": 1777796928, "model": "mimo-v2.5-pro", "choices": [{"index": 0, "delta": {"role": null, "content": null, "reasoning_content": null, "tool_calls": null}, "logprobs": null, "finish_reason": "tool_calls", "matched_stop": 151645}], "usage": null}, {"id": "6b11eecaaa7441f0b50c63958c2df43e", "choices": [], "created": 1777796928, "model": "mimo-v2.5-pro", "object": "chat.completion.chunk", "usage": {"completion_tokens": 325, "prompt_tokens": 52414, "total_tokens": 52739, "completion_tokens_details": {"reasoning_tokens": 8}, "prompt_tokens_details": {"cached_tokens": 51776}}}], "prompt_tokens": 52414, "completion_tokens": 325, "request_id": "20260503082841227802967gRhh0rVy"}
```

这样一条数据大致分为两个主要部分：
1. messages字段：标准的openai格式messages，包含过往轮次的交互、工具调用、工具结果等，其中包含完整的tools列表；
2. response字段：标准的openai格式流式返回内容，为列表储存的多个chunk，每个chunk可能含有reasoning content, content或者tool call内容或者最终的结束和usage内容；

还有其他内容：开头的metadata内容等。

## 转换目标
- 最终的目标是将u2claw数据转换为类似unirouter数据的形式，使得可以直接利用当前从unirouter数据处理获得对话数据和unisound data格式数据的pipeline。这样考虑的原因是u2claw数据同样存在严重的重叠问题，需要利用已有的session merge流程将同一个多轮对话展开的多条数据最终合并为一条，减少后面round feedback等甄别和评估流程的处理压力。
- 考虑到数据特点，也可以考虑在u2claw数据的基础上独立实现session merge，再全部或部分复用已有的round feedback等pipeline流程。


## 转换思路

u2claw数据的特点是最后一轮response以流式chunk的形式存在，需要进行组合才能获得最后一轮的assistant角色内容。处于减少计算量的考虑，大体而言，可以按照如下思路考虑转换：
1. 进行session merge: 首先进行session merge，将同一个对话的分条数据合并或者取最长者留存，减少待处理数据量。考虑到有可能不同步骤的assistant可能丢弃tool res，这一步的判断可以根据user 字段来作为依据；merge的目标是每一轮交互的user，assistant，tool，tool result内容都完整保留，且将所有源于同一个对话的多条数据合并为一条；
2. 组合最后一轮的assistant内容：将response字段的每个chunk内容逐个组合，构建最后一个assistant角色内容的text，reasoning content和tool calls，作为成型的该条数据的最后一个assistant加入messages；
3. 组合外部metadata，整理为已有pipeline（或者某个pipeline中间件作为入口）可以直接利用的格式，从而使得可以进行后续的流程利用。

## 实现标准

实现后应当符合下面的验收标准：
1. 转换后的u2claw数据不应该丢失信息，转换应当是无损的；
2. 转换后的u2claw数据应当可以进入已有的pipeline（从头，或者如果转换时就已经进行了session merge 的话从中间），走完round feedback等后续流程，产出符合当前pipeline要求的数据，并能转换为unisound data format
3. 已有的容器服务中整合新的模块，监视u2claw数据源，执行自动的增量转换（在没有存量的情况下冷启动处理全部数据）和处理；
4. u2claw数据的round feedback处理和unirouter的处理共用同一个llm并发限制；
5. 转换过程应当支持并行处理以加快流程。
