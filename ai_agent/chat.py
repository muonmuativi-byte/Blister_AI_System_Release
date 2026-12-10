from ai_agent.agent import ask_ai



print("==============================")
print("      Blister AI Assistant")
print("==============================")
print("Nhập câu hỏi. Gõ exit để thoát.")
print()



while True:


    question = input("Bạn: ")



    if question.lower() == "exit":

        print("Đóng AI Agent")

        break



    try:


        answer = ask_ai(question)


        print()

        print("AI:")

        print(answer)

        print()


    except Exception as e:


        print()

        print("AI Agent Error:")

        print(e)

        print()