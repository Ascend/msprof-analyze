/*
 * -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */

#pragma once
#include <cstdio>
#include <cstring>

#define FILENAME (strrchr("/" __FILE__, '/') + 1)
#define DEBUG(format, ...)                                                         \
    do                                                                             \
    {                                                                              \
        printf("[DEBUG] [%s:%d] " format "\n", FILENAME, __LINE__, ##__VA_ARGS__); \
    } while (0)

#define INFO(format, ...)                                                         \
    do                                                                            \
    {                                                                             \
        printf("[INFO] [%s:%d] " format "\n", FILENAME, __LINE__, ##__VA_ARGS__); \
    } while (0)

#define WARNING(format, ...)                                                         \
    do                                                                               \
    {                                                                                \
        printf("[WARNING] [%s:%d] " format "\n", FILENAME, __LINE__, ##__VA_ARGS__); \
    } while (0)

#define ERROR(format, ...)                                                         \
    do                                                                             \
    {                                                                              \
        printf("[ERROR] [%s:%d] " format "\n", FILENAME, __LINE__, ##__VA_ARGS__); \
    } while (0)
