import copy
from llama_handler import query_and_parse_json as query_llama_json
from claude_handler import query_and_parse_json_claude as query_claude_json
from handler_1 import query_and_parse_json_model1 as query_model1_json
from handler_2 import query_and_parse_json_model2 as query_model2_json
from gemini_handler import query_and_parse_json_gemini
from Perplexity_handler import query_and_parse_json_perplexity
from chatgpt_handler import query_and_parse_json as query_openai_json
from grok_handler import query_and_parse_json as query_x_json


def query_all_models(prompt: str) -> dict:
    """Query all models and return responses (always attempts all, on-the-fly config if needed)."""
    responses = {}
    
    # LLaMA
    try:
        responses['llama'] = query_llama_json(prompt)
    except Exception as e:
        responses['llama'] = {"error": f"LLaMA query failed: {str(e)}"}
    
    try:
        responses['Open AI'] = query_openai_json(prompt)
    except Exception as e:
        responses['Open AI'] = {"error": f"Open AI query failed: {str(e)}"}
    
    try:
        responses['GROK'] = query_x_json(prompt)
    except Exception as e:
        responses['GROK'] = {"error": f"X query failed: {str(e)}"}
    
    # Claude
    try:
        responses['claude'] = query_claude_json(prompt)
    except Exception as e:
        responses['claude'] = {"error": f"Claude query failed: {str(e)}"}

        # Claude
    try:
        responses['model1'] = query_model1_json(prompt)
    except Exception as e:
        responses['model1'] = {"error": f"Model 1 query failed: {str(e)}"}
    
        # Claude
    try:
        responses['model2'] = query_model2_json(prompt)
    except Exception as e:
        responses['model2'] = {"error": f"Model 2 query failed: {str(e)}"}
    
    # Gemini - standalone call (auto-configures)
    try:
        responses['gemini'] = query_and_parse_json_gemini(prompt)
    except Exception as e:
        responses['gemini'] = {"error": f"Gemini query failed: {str(e)}"}
    
    # Perplexity - standalone call (auto-configures)
    try:
        responses['perplexity'] = query_and_parse_json_perplexity(prompt)
    except Exception as e:
        responses['perplexity'] = {"error": f"Perplexity query failed: {str(e)}"}
    
    # Validate: Check for duplicates
    if len(set(responses.keys())) != len(responses):
        print("Warning: Duplicate keys detected in responses; sanitizing...")
        responses = dict(copy.deepcopy(responses))
    
    return responses